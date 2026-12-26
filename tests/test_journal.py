import multiprocessing
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from kompas_mcp24.journal import Journal


def hold_gate(root, entered, release):
    journal = Journal(Path(root))
    with journal.gate():
        entered.set()
        release.wait(10)


class JournalTests(unittest.TestCase):
    def test_new_journal_opens_during_an_uncommitted_coordination_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shared = root / "coordination"
            first = Journal(root / "first", shared)
            with first.connection() as writer:
                writer.execute("INSERT INTO coordination.checkpoints VALUES ('part', 'digest', '{}')")
                second = Journal(root / "second", shared)
                self.assertEqual(second.history("new"), [])
                self.assertIsNone(second.checkpoint_at("part"))
            self.assertEqual(second.checkpoint_at("part"), {})

    def test_existing_schema_opens_during_an_uncommitted_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = Journal(Path(tmp))
            with journal.connection() as writer:
                writer.execute("BEGIN IMMEDIATE")
                self.assertEqual(Journal(Path(tmp)).history("new"), [])

    def test_failed_schema_install_does_not_leave_half_a_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "claims.sqlite3"
            with closing(sqlite3.connect(path)) as db:
                # An incompatible pre-existing table makes CREATE INDEX fail.
                db.execute("CREATE TABLE checkpoints (address TEXT PRIMARY KEY)")
                with self.assertRaises(sqlite3.OperationalError):
                    Journal(Path(tmp))
                with closing(sqlite3.connect(Path(tmp) / "journal.sqlite3")) as local:
                    self.assertIsNone(local.execute("SELECT 1 FROM sqlite_master").fetchone())
                self.assertIsNone(db.execute("SELECT 1 FROM sqlite_master WHERE name='claims'").fetchone())
                db.execute("DROP TABLE checkpoints")
            self.assertEqual(Journal(Path(tmp)).history("new"), [])

    def test_another_shared_client_can_initialize_while_a_batch_owns_the_writer_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = Journal(root / "writer", root / "coordination")
            with first.gate():
                second = Journal(root / "reader", root / "coordination")
                self.assertEqual(second.history("unopened-document"), [])

    def test_two_shared_clients_of_one_kompas_window_cannot_both_drive_ui(self):
        from kompas_mcp24.common import CadError
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            left = Journal(root/"one", root/"workspace")
            right = Journal(root/"two", root/"workspace")
            desc = {"mode":"shared","instance":"first-client","pid":12345}
            left.save({"id":"a","descriptor":desc,"address":"shared|a","known":{},
                       "step":{"expires_at":time.time()+60}}, "ui_step")
            with self.assertRaises(CadError) as caught:
                right.guard_other_journals("shared", "kompas-window:12345", "shared|b")
            self.assertEqual(caught.exception.code, "window_busy")

    def test_second_process_cannot_enter_gate_until_first_leaves(self):
        with tempfile.TemporaryDirectory() as root:
            Journal(Path(root))
            ctx = multiprocessing.get_context("spawn")
            entered, release, entered2, release2 = (ctx.Event() for _ in range(4))
            first = ctx.Process(target=hold_gate, args=(root, entered, release))
            second = ctx.Process(target=hold_gate, args=(root, entered2, release2))
            first.start()
            try:
                self.assertTrue(entered.wait(6))
                second.start()
                self.assertFalse(entered2.wait(0.35))
                release.set()
                self.assertTrue(entered2.wait(6))
            finally:
                release.set()
                release2.set()
                first.join(10)
                if second.pid is not None:
                    second.join(10)
            self.assertEqual((first.exitcode, second.exitcode), (0, 0))
