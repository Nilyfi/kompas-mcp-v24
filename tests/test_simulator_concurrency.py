import errno
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from kompas_mcp24.common import CadError
from kompas_mcp24 import simulator_publish
from kompas_mcp24.simulator import SimulatorBackend
from kompas_mcp24.workflow import Workflow


class ConcurrentSaveTests(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.backend = SimulatorBackend(self.root / "drawings")
        self.flow = Workflow(self.root / "state", self.backend)
        opened = self.flow.document("create", "sample.cad24.json")
        self.doc = opened["document_id"]
        self.path = self.backend.workspace / "sample.cad24.json"
        plan = self.plan({"id": "neighbor", "op": "line", "start": [0, 0], "end": [1, 1]})
        saved = self.flow.apply(self.doc, plan["plan_id"], plan["revision"], "setup")
        self.neighbor = saved["operations"][0]["ref"]
        self.circle = self.plan({"id": "circle", "op": "circle", "center": [0, 0], "radius": 2})

    def plan(self, operation):
        return self.flow.plan(self.doc, {"view": "main", "frame": "view_mm", "operations": [operation]})

    def manual_version(self, end):
        data = json.loads(self.path.read_bytes())
        data["entities"][self.neighbor]["geometry"]["end"] = end
        return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode()

    def apply_after_staging(self, manual_save):
        fsync = os.fsync
        run_once = [manual_save]

        def sync_then_edit(fd):
            fsync(fd)
            if run_once:
                run_once.pop()()

        with patch.object(os, "fsync", side_effect=sync_then_edit):
            return self.flow.apply(self.doc, self.circle["plan_id"], self.circle["revision"], "racing-save")

    def check_race(self, save):
        manual = self.manual_version([8, 9])
        result = self.apply_after_staging(lambda: save(manual))
        self.assertEqual(self.path.read_bytes(), manual, "the manual drawing must remain byte-for-byte intact")
        operation = result["operations"][0]
        self.assertEqual(operation["status"], "write_conflict")
        self.assertEqual(operation["write_status"], "not_applied")
        self.assertNotIn("ref", operation)

    def test_external_in_place_save_wins_at_publication(self):
        self.check_race(self.path.write_bytes)

    def test_external_atomic_rename_save_wins_at_publication(self):
        def manual_save(data):
            temporary = self.path.with_name("editor-save.tmp")
            temporary.write_bytes(data)
            os.replace(temporary, self.path)

        self.check_race(manual_save)

    def create_direct(self):
        doc = self.backend.open_document(self.path, False, {})
        return self.backend.create(doc, {"op": "circle", "view": "main",
                                         "params": {"center": [0, 0], "radius": 2}}, {})

    def test_save_at_capture_and_an_even_newer_save_during_rollback(self):
        older = self.manual_version([5, 6])
        latest = self.manual_version([17, 18])
        rename, link = os.rename, os.link

        def save_before_capture(src, dst):
            if Path(src) == self.path:
                editor = self.path.with_name("editor.save")
                editor.write_bytes(older)
                os.replace(editor, self.path)
            return rename(src, dst)

        def save_before_restore(src, dst, **kwargs):
            if Path(dst) == self.path:
                self.path.write_bytes(latest)
            return link(src, dst, **kwargs)

        with patch.object(os, "rename", side_effect=save_before_capture), \
                patch.object(os, "link", side_effect=save_before_restore), self.assertRaises(CadError) as caught:
            self.create_direct()
        self.assertEqual(caught.exception.code, "write_conflict")
        self.assertEqual(caught.exception.details["write_status"], "not_applied")
        self.assertEqual(self.path.read_bytes(), latest)
        self.assertEqual(Path(caught.exception.details["recovery_path"]).read_bytes(), older)

    def test_partial_manual_save_is_preserved_even_when_post_read_cannot_parse_it(self):
        partial = b'{"format":'
        result = self.apply_after_staging(lambda: self.path.write_bytes(partial))
        self.assertEqual(self.path.read_bytes(), partial)
        self.assertEqual(result["operations"][0]["status"], "write_conflict")
        self.assertEqual(result["operations"][0]["write_status"], "not_applied")

    def test_failed_staging_cannot_take_credit_for_a_matching_manual_object(self):
        manual = json.loads(self.path.read_bytes())
        manual["entities"]["drawn-in-editor"] = {
            "kind": "circle", "view": "main", "geometry": {"center": [0, 0], "radius": 2, "style": "Основная"}
        }
        saved = json.dumps(manual).encode()

        def storage_full(fd):
            self.path.write_bytes(saved)
            raise OSError(errno.ENOSPC, "staged data could not be flushed")

        with patch.object(os, "fsync", side_effect=storage_full):
            result = self.flow.apply(self.doc, self.circle["plan_id"], self.circle["revision"], "full-disk")
        operation = result["operations"][0]
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(operation["write_status"], "not_applied")
        self.assertNotIn("ref", operation)

    def test_process_death_after_capture_recovers_original_on_reopen(self):
        original = self.path.read_bytes()
        program = """
import os
import sys
from pathlib import Path
from kompas_mcp24.simulator import SimulatorBackend
path = Path(sys.argv[1])
backend = SimulatorBackend(path.parent)
doc = backend.open_document(path, False, {})
rename = os.rename
def interrupted(src, dst):
    result = rename(src, dst)
    if Path(src) == path:
        os._exit(71)
    return result
os.rename = interrupted
backend.create(doc, {"op":"circle", "view":"main", "params":{"center":[0, 0], "radius":2}}, {})
"""
        child = subprocess.run([sys.executable, "-B", "-c", program, str(self.path)],
                               capture_output=True, timeout=10, cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(child.returncode, 71, child.stderr)
        self.backend.open_document(self.path, False, {})
        self.assertEqual(self.path.read_bytes(), original)

    def test_process_death_before_publication_never_binds_a_matching_manual_object(self):
        program = """
import json, os, sys
from pathlib import Path
from kompas_mcp24.simulator import SimulatorBackend
from kompas_mcp24.workflow import Workflow
root, key, plan, revision = sys.argv[1:]
root = Path(root)
backend = SimulatorBackend(root / "drawings")
flow = Workflow(root / "state", backend)
path = backend.workspace / "sample.cad24.json"
def crash(_):
    data = json.loads(path.read_bytes())
    data["entities"]["manual"] = {"kind":"circle", "view":"main",
        "geometry":{"center":[0,0], "radius":2, "style":"Основная"}}
    path.write_text(json.dumps(data),encoding="utf-8")
    os._exit(71)
os.fsync = crash
flow.apply(key,plan,revision,"lost-writer")
"""
        run = subprocess.run([sys.executable,"-B","-c",program,str(self.root),self.doc,
                              self.circle["plan_id"],self.circle["revision"]],
                             cwd=Path(__file__).resolve().parents[1],capture_output=True,timeout=10)
        self.assertEqual(run.returncode, 71, run.stderr)
        restarted = Workflow(self.root / "state", SimulatorBackend(self.backend.workspace))
        seen = restarted.inspect(self.doc)
        self.assertIn("manual", seen["scope_objects"])
        self.assertIsNone(seen["objects"]["circle"].get("ref"))
        self.assertNotEqual(seen["objects"]["circle"]["status"], "verified")
        old_run = restarted.journal.load(self.doc)["runs"]["lost-writer"]["results"]["circle"]
        self.assertNotEqual(old_run["write_status"], "applied")

    def test_lost_writer_reply_after_own_publication_uses_the_reserved_reference(self):
        publish_file = self.backend._write
        def already_published(*args, **kwargs):
            publish_file(*args, **kwargs)
            raise KeyboardInterrupt
        with patch.object(self.backend, "_write", side_effect=already_published), self.assertRaises(KeyboardInterrupt):
            self.flow.apply(self.doc,self.circle["plan_id"],self.circle["revision"],"lost-writer")
        restarted = Workflow(self.root / "state", SimulatorBackend(self.backend.workspace))
        seen = restarted.inspect(self.doc)
        ref = seen["objects"]["circle"]["ref"]
        self.assertEqual(seen["objects"]["circle"]["status"], "verified")
        self.assertIn(ref,seen["scope_objects"])
        self.assertEqual(len(seen["scope_objects"]), 2)

    def test_volume_without_hard_links_keeps_an_existing_drawing_in_place(self):
        original = self.path.read_bytes()
        with patch.object(os, "link", side_effect=OSError(errno.ENOTSUP, "unsupported")), \
                self.assertRaises(CadError) as caught:
            self.create_direct()
        self.assertEqual(caught.exception.code, "write_conflict")
        self.assertEqual(caught.exception.details["write_status"], "not_applied")
        self.assertEqual(self.path.read_bytes(), original)

    def test_already_open_writer_completes_after_conflict_on_normal_windows_save(self):
        if os.name != "nt":
            self.skipTest("Windows ordinary writable handles deny rename")
        manual = self.manual_version([22, 23])
        with self.path.open("r+b") as editor, self.assertRaises(CadError) as caught:
            try:
                self.create_direct()
            finally:
                editor.seek(0)
                editor.write(manual)
                editor.truncate()
        self.assertEqual(caught.exception.code, "write_conflict")
        self.assertEqual(self.path.read_bytes(), manual)

    @unittest.skipUnless(os.name == "nt", "Windows handle sharing")
    def test_writer_that_allows_rename_keeps_its_actual_inode_at_the_drawing_path(self):
        import _winapi
        import msvcrt

        manual = self.manual_version([43, 44])
        handle = _winapi.CreateFile(str(self.path), _winapi.GENERIC_WRITE, 1 | 2 | 4,
                                    0, _winapi.OPEN_EXISTING, 0, 0)
        with os.fdopen(msvcrt.open_osfhandle(handle, os.O_BINARY), "wb") as editor:
            with self.assertRaises(CadError) as caught:
                self.create_direct()
            editor.write(manual)
            editor.truncate()
        self.assertEqual(caught.exception.code, "write_conflict")
        self.assertEqual(caught.exception.details["write_status"], "not_applied")
        self.assertEqual(self.path.read_bytes(), manual)

    def test_late_write_on_a_volume_without_a_write_lease_remains_recoverable_after_restart(self):
        # Model a filesystem lacking leases. Editing the retained name writes
        # exactly the inode that a POSIX editor's open descriptor still owns.
        @contextmanager
        def no_lease(path):
            with path.open("rb") as old:
                yield old, False

        manual = self.manual_version([30, 31])
        baseline = set(self.path.parent.rglob("*.watched.cad24.json"))
        with patch.object(simulator_publish, "_guard_displaced", no_lease):
            self.create_direct()
        captured, = set(self.path.parent.rglob("*.watched.cad24.json")) - baseline
        captured.write_bytes(manual)
        reopened = SimulatorBackend(self.path.parent)
        with self.assertRaises(CadError) as caught:
            reopened.open_document(self.path, False, {})
        self.assertEqual(caught.exception.code, "write_conflict")
        self.assertEqual(Path(caught.exception.details["recovery_path"]).read_bytes(), manual)
