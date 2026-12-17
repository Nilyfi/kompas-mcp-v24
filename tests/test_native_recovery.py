"""Crash recovery across isolated NativeBackends. The private "CDWs" contain only JSON."""
import asyncio
import hashlib
import json
import multiprocessing
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kompas_mcp24.common import CadError
from kompas_mcp24.native import NativeBackend
from kompas_mcp24.native_windows import WindowsPort
from kompas_mcp24.workflow import Workflow
from test_native import Collection, TestDocument, TestPort


class SavedCircles(TestDocument):
    def Save(self):
        rows = [[c.Xc, c.Yc, c.Radius] for c in self.view.Circles]
        Path(self.PathName).write_text(json.dumps(rows), encoding="utf-8")
        self.Changed = False

    def circle(self, x, y, radius):
        item = self.view.Circles.Add()
        item.Xc, item.Yc, item.Radius = x, y, radius
        item.Update()
        self.Changed = True


class SavedDocuments(Collection):
    def __init__(self, port, first_ref):
        super().__init__()
        self.port = port
        self.first_ref = first_ref

    def Open(self, path, visible, read_only):
        doc = SavedCircles(path)
        doc.Reference = 42 + len(self)
        doc.view.X = getattr(self.port, "view_x", 0)
        doc.LayoutSheets = Collection([None] * getattr(self.port, "sheet_count", 1))
        doc.view.next_ref = self.first_ref
        for x, y, radius in json.loads(Path(path).read_text(encoding="utf-8")):
            doc.circle(x, y, radius)
        doc.Changed = False
        self.append(doc)
        self.port.ActiveDocument = doc
        if getattr(self.port, "after_open", None):
            self.port.after_open(doc)
        return doc


def port_for_files(first_ref):
    port = TestPort()
    port.Documents = SavedDocuments(port, first_ref)
    return port


def serve_recovery_fixture():
    """Exercise the shipped stdio entry point with the same isolated, JSON-only adapter port."""
    from kompas_mcp24.server import main
    with patch("kompas_mcp24.native.WindowsPort.start", return_value=port_for_files(900)):
        main(["--backend", "kompas", "--trial", "--workspace", sys.argv[1], "--state-dir", sys.argv[2]])


PLAN = {"view": "main", "frame": "view_mm", "operations": [
    {"id": "wire", "op": "circle", "center": [0, 0], "radius": 2}]}


def interrupted_writer(workspace, state_dir, result_file, scenario):
    """Only the port is artificial. Persist a real journal intent and lose focus after Add."""
    port = port_for_files(100)
    with patch("kompas_mcp24.native.WindowsPort.start", return_value=port):
        backend = NativeBackend(workspace, trial=True)
        try:
            flow = Workflow(state_dir, backend)
            doc = flow.document("open", "manual.cdw")
            plan = flow.plan(doc["document_id"], PLAN)
            create = backend.create

            def interrupt_after_create(*args):
                ref = create(*args)
                held = port.ActiveDocument
                if scenario == "ambiguous":
                    held.circle(0, 0, 2)
                if scenario != "unsaved":
                    held.Save()
                if scenario == "ambiguous":
                    # This path stores an unresolved 'known' row after a partial enumeration.
                    held.view.inventory_error = True
                else:
                    port.ActiveDocument = None
                return ref

            with patch.object(backend, "create", side_effect=interrupt_after_create):
                reply = flow.apply(doc["document_id"], plan["plan_id"], plan["revision"], "old-key")
            metadata = {k: doc[k] for k in ("document_id", "path", "instance")}
            metadata.update(plan_id=plan["plan_id"], revision=plan["revision"], pid=os.getpid(),
                            write_status=reply["operations"][0]["write_status"])
            Path(result_file).write_text(json.dumps(metadata), encoding="utf-8")
        finally:
            backend.close()


class NativeRecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="native-recovery-fixture-")
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.workspace = root / "private"
        self.workspace.mkdir()
        self.state = root / "journal"
        self.report = root / "producer.json"
        self.original = self.workspace / "manual.cdw"
        self.original.write_text("[[8, 5, 1]]", encoding="utf-8")
        self.port = port_for_files(400)
        self.backend = NativeBackend(self.workspace, trial=True)
        self.addCleanup(self.backend.close)

    def interrupt(self, scenario="saved", separate_process=False):
        args = (self.workspace, self.state, self.report, scenario)
        if separate_process:
            proc = multiprocessing.get_context("spawn").Process(target=interrupted_writer, args=args)
            proc.start()
            proc.join(12)
            self.assertEqual(proc.exitcode, 0)
        else:
            interrupted_writer(*args)
        data = json.loads(self.report.read_text(encoding="utf-8"))
        self.assertEqual(data["write_status"], "unknown")
        self.flow = Workflow(self.state, self.backend)
        self.start = self.enterContext(patch("kompas_mcp24.native.WindowsPort.start", return_value=self.port))
        return data

    def expect_code(self, code, fn, *args, **kwargs):
        with self.assertRaises(CadError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def recover(self, document, **kwargs):
        return self.flow.document("recover", document_id=document["document_id"], **kwargs)

    def test_saved_result_after_stdio_owner_exits_is_rebound_only_in_new_copy(self):
        old = self.interrupt(separate_process=True)
        self.assertNotEqual(old["pid"], os.getpid())
        old_path = Path(old["path"])
        saved_bytes = old_path.read_bytes()
        self.expect_code("stale_document", self.flow.inspect, old["document_id"])
        self.expect_code("recovery_required", self.flow.document, "open", old["path"])
        recovered = self.recover(old)
        self.assertNotEqual(recovered["document_id"], old["document_id"])
        self.assertNotEqual(recovered["instance"], old["instance"])
        self.assertNotEqual(Path(recovered["path"]), old_path)
        evidence = recovered["recovery"]
        self.assertEqual(evidence["source_sha256"], hashlib.sha256(saved_bytes).hexdigest())
        self.assertEqual(evidence["operations"]["wire"]["previous_write_status"], "unknown")
        self.assertEqual(evidence["operations"]["wire"]["saved_state"], "matched")
        self.assertEqual(recovered["bindings"]["wire"]["ref"], "402")
        self.assertIsNotNone(self.flow.journal.load(old["document_id"])["intent"])
        self.expect_code("idempotency_conflict", self.flow.apply, recovered["document_id"], recovered["plan_id"],
                         recovered["revision"], "old-key")
        replay = self.flow.apply(recovered["document_id"], recovered["plan_id"], recovered["revision"], "new-key")
        self.assertEqual(replay["status"], "verified")
        self.assertTrue(replay["operations"][0]["reused"])
        self.assertEqual(self.recover(old)["document_id"], recovered["document_id"])
        self.assertEqual(len(self.port.Documents), 1)
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 2)
        self.assertEqual(old_path.read_bytes(), saved_bytes)
        self.assertEqual(self.original.read_text(encoding="utf-8"), "[[8, 5, 1]]")
        self.expect_code("recovery_required", self.flow.document, "reopen", document_id=old["document_id"])

    def test_stdio_client_recovers_and_reads_the_new_revision_after_producer_exit(self):
        from mcp import ClientSession, StdioServerParameters
        from mcp.client.stdio import stdio_client
        old = self.interrupt(separate_process=True)
        tests = Path(__file__).resolve().parent
        params = StdioServerParameters(
            command=sys.executable, cwd=str(tests.parent),
            args=["-c", "from test_native_recovery import serve_recovery_fixture; serve_recovery_fixture()",
                  str(self.workspace), str(self.state)],
            env={"PYTHONPATH": str(tests) + os.pathsep + str(tests.parent), "PYTHONIOENCODING": "utf-8"})

        async def recover_via_stdio():
            async with stdio_client(params) as (reader, writer), ClientSession(reader, writer) as client:
                await client.initialize()
                result = await client.call_tool("cad_document", {"action": "recover", "document_id": old["document_id"]})
                self.assertFalse(result.isError, result.content)
                doc = result.structuredContent
                self.assertNotEqual(doc["document_id"], old["document_id"])
                self.assertEqual(doc["recovery"]["operations"]["wire"]["previous_write_status"], "unknown")
                read = await client.call_tool("cad_inspect", {"document_id": doc["document_id"], "targets": ["wire"]})
                self.assertFalse(read.isError, read.content)
                self.assertEqual(read.structuredContent["objects"]["wire"]["ref"], "902")
                self.assertEqual(read.structuredContent["revision"], doc["revision"])
        asyncio.run(recover_via_stdio())

    def test_unsaved_write_remains_unknown_and_new_request_targets_proven_saved_baseline(self):
        old = self.interrupt("unsaved")
        recovered = self.recover(old)
        history = recovered["recovery"]["operations"]["wire"]
        self.assertEqual((history["previous_write_status"], history["saved_state"]), ("unknown", "absent"))
        self.assertIsNone(recovered["bindings"].get("wire", {}).get("ref"))
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 1)
        self.expect_code("idempotency_conflict", self.flow.apply, recovered["document_id"], recovered["plan_id"],
                         old["revision"], "old-key")
        args = (recovered["document_id"], recovered["plan_id"], recovered["revision"], "new-key")
        self.assertEqual(self.flow.apply(*args)["status"], "verified")
        self.assertEqual(self.flow.apply(*args)["status"], "verified")
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 2)
        self.assertEqual(json.loads(Path(old["path"]).read_bytes()), [[8, 5, 1]])
        self.assertIsNotNone(self.flow.journal.load(old["document_id"])["intent"])

    def test_manual_match_after_proven_absence_blocks_retry_even_with_new_inspected_revision(self):
        old = self.interrupt("unsaved")
        recovered = self.recover(old)
        self.port.ActiveDocument.circle(0, 0, 2)
        doc_id = recovered["document_id"]
        fresh = self.flow.inspect(doc_id, ["wire"])
        self.assertNotEqual(fresh["revision"], recovered["revision"])
        self.assertEqual(fresh["objects"]["wire"]["status"], "unknown")
        self.assertEqual(fresh["objects"]["wire"]["candidates"], ["402"])
        apply = self.flow.apply(doc_id, recovered["plan_id"], fresh["revision"], "new")
        self.assertEqual(apply["operations"][0]["write_status"], "unknown")
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 2)

    def test_later_restart_does_not_adopt_a_manual_match_added_to_proven_empty_branch(self):
        old = self.interrupt("unsaved")
        first = self.recover(old)
        self.port.ActiveDocument.circle(0, 0, 2)
        self.port.ActiveDocument.Save()
        self.backend.close()
        next_backend = NativeBackend(self.workspace, trial=True)
        self.addCleanup(next_backend.close)
        self.start.return_value = port_for_files(700)
        self.flow = Workflow(self.state, next_backend)
        fresh = self.recover(old)
        record = fresh["bindings"]["wire"]
        self.assertIsNone(record["ref"])
        self.assertEqual(record["candidates"], ["702"])
        self.assertEqual(fresh["recovery"]["source_document_id"], first["document_id"])
        result = self.flow.apply(fresh["document_id"], fresh["plan_id"], fresh["revision"], "new-key")
        self.assertEqual(result["operations"][0]["write_status"], "unknown")

    def test_absence_of_original_geometry_cannot_authorize_a_changed_plan_matching_a_manual_object(self):
        old = self.interrupt("unsaved")
        recovered = self.recover(old)
        different = {"view": "main", "frame": "view_mm", "operations": [
            {"id": "wire", "op": "circle", "center": [8, 5], "radius": 1}]}
        plan = self.flow.plan(recovered["document_id"], different)
        result = self.flow.apply(recovered["document_id"], plan["plan_id"], plan["revision"], "changed-request")
        self.assertEqual(result["operations"][0]["status"], "conflicting_binding")
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 1)

    def test_plain_open_of_registered_recovery_copy_keeps_old_key_and_reads_manual_candidate(self):
        old = self.interrupt("unsaved")
        first = self.recover(old)
        self.port.ActiveDocument.circle(0, 0, 2)
        self.port.ActiveDocument.Save()
        self.backend.close()
        new_backend = NativeBackend(self.workspace, trial=True)
        self.addCleanup(new_backend.close)
        self.start.return_value = port_for_files(700)
        self.flow = Workflow(self.state, new_backend)
        fresh = self.flow.document("open", path=first["path"])
        self.assertEqual(fresh["bindings"]["wire"]["status"], "unknown")
        self.assertEqual(fresh["bindings"]["wire"]["candidates"], ["702"])
        self.expect_code("idempotency_conflict", self.flow.apply, fresh["document_id"], fresh["plan_id"],
                         fresh["revision"], "old-key")

    def test_checkpoint_reopen_keeps_prior_keys_for_an_absence_that_still_holds(self):
        old = self.interrupt("unsaved")
        first = self.recover(old)
        checkpoint = self.flow.checkpoint(first["document_id"], "checkpoint.cdw", first["revision"])
        reopened = self.flow.document("open", path=checkpoint["path"])
        self.expect_code("idempotency_conflict", self.flow.apply, reopened["document_id"], reopened["plan_id"],
                         reopened["revision"], "old-key")
        applied = self.flow.apply(reopened["document_id"], reopened["plan_id"], reopened["revision"], "new-key")
        self.assertEqual(applied["status"], "verified")

    def test_ambiguous_saved_candidates_can_be_inspected_and_no_key_adds_another_circle(self):
        old = self.interrupt("ambiguous")
        recovered = self.recover(old)
        wire = recovered["bindings"]["wire"]
        self.assertEqual(wire["status"], "ambiguous")
        self.assertEqual(set(wire["candidates"]), {"402", "403"})
        facts = self.flow.inspect(recovered["document_id"], wire["candidates"])
        self.assertEqual(set(facts["scope_objects"]), {"402", "403"})
        for name in ("retry-one", "retry-two"):
            result = self.flow.apply(recovered["document_id"], recovered["plan_id"], facts["revision"], name)
            self.assertEqual(result["operations"][0]["write_status"], "unknown")
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 3)
        self.assertEqual(self.flow.journal.load(old["document_id"])["known"]["wire"]["status"], "unknown")
        other = {"view": "main", "frame": "view_mm", "operations": [
            {"id": "independent", "op": "circle", "center": [20, 30], "radius": 4}]}
        plan = self.flow.plan(recovered["document_id"], other)
        result = self.flow.apply(recovered["document_id"], plan["plan_id"], plan["revision"], "independent")
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 4)
        self.assertEqual(len(json.loads(Path(old["path"]).read_bytes())), 3)

    def test_manual_identical_circle_on_disk_cannot_be_adopted_or_duplicated(self):
        self.original.write_text("[[0, 0, 2]]", encoding="utf-8")
        old = self.interrupt("unsaved")
        recovered = self.recover(old)
        wire = recovered["bindings"]["wire"]
        self.assertIsNone(wire["ref"])
        self.assertEqual(wire["candidates"], ["401"])
        self.assertEqual(self.flow.apply(recovered["document_id"], recovered["plan_id"],
                                       recovered["revision"], "new")["operations"][0]["write_status"], "unknown")
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 1)

    def test_changed_view_still_opens_inspectable_copy_and_prevents_automatic_binding(self):
        old = self.interrupt()
        self.port.view_x = 35
        recovered = self.recover(old)
        self.assertEqual(recovered["views"]["main"]["origin"], [35, 0])
        self.assertEqual(recovered["recovery"]["operations"]["wire"]["previous_write_status"], "unknown")
        wire = recovered["bindings"]["wire"]
        self.assertIsNone(wire["ref"])
        facts = self.flow.inspect(recovered["document_id"], wire["candidates"])
        self.assertEqual(set(facts["scope_objects"]), {"402"})
        self.expect_code("stale_plan", self.flow.apply, recovered["document_id"], recovered["plan_id"],
                         recovered["revision"], "changed-view")

    def test_sheet_count_changed_on_disk_cannot_prove_a_single_new_object(self):
        old = self.interrupt()
        self.port.sheet_count = 2
        recovered = self.recover(old)
        self.assertIsNone(recovered["bindings"]["wire"]["ref"])
        self.assertEqual(recovered["recovery"]["operations"]["wire"]["saved_state"], "unresolved")

    def test_unsaved_manual_change_in_new_window_cannot_be_reported_as_a_saved_result(self):
        old = self.interrupt("unsaved")
        self.port.after_open = lambda doc: doc.circle(0, 0, 2)
        recovered = self.recover(old)
        self.assertIsNone(recovered["bindings"]["wire"]["ref"])
        self.assertFalse(recovered["recovery"]["copy_unmodified_at_read"])
        self.assertEqual(recovered["recovery"]["operations"]["wire"]["saved_state"], "unresolved")
        self.assertEqual(json.loads(Path(recovered["path"]).read_bytes()), [[8, 5, 1]])

    def test_retry_after_first_copy_read_fails_reuses_the_same_private_document(self):
        old = self.interrupt()
        with patch.object(self.backend, "snapshot", side_effect=CadError("native_call_failed", "synthetic interruption")):
            self.expect_code("native_call_failed", self.recover, old)
        recovered = self.recover(old)
        self.assertEqual(self.port.Documents.Count, 1)
        self.assertEqual(recovered["bindings"]["wire"]["ref"], "402")

    def test_source_replaced_during_read_cannot_receive_a_report_for_the_old_bytes(self):
        old = self.interrupt()
        snapshot = self.backend.snapshot
        def concurrent_save(doc):
            observed = snapshot(doc)
            Path(old["path"]).write_text("[[77, 3, 5]]", encoding="utf-8")
            return observed
        with patch.object(self.backend, "snapshot", side_effect=concurrent_save):
            self.expect_code("unstable_file", self.recover, old)
        self.assertIsNotNone(self.flow.journal.load(old["document_id"])["intent"])

    def test_later_restart_starts_from_latest_saved_branch_and_keeps_all_prior_keys(self):
        old = self.interrupt("unsaved")
        first = self.recover(old)
        self.flow.apply(first["document_id"], first["plan_id"], first["revision"], "copy-write")
        self.port.ActiveDocument.Save()
        self.backend.close()
        next_backend = NativeBackend(self.workspace, trial=True)
        self.addCleanup(next_backend.close)
        self.start.return_value = port_for_files(700)
        self.flow = Workflow(self.state, next_backend)
        next_copy = self.recover(old)
        self.assertEqual(next_copy["recovery"]["source_document_id"], first["document_id"])
        self.assertEqual(next_copy["bindings"]["wire"]["ref"], "702")
        for key in ("old-key", "copy-write"):
            self.expect_code("idempotency_conflict", self.flow.apply, next_copy["document_id"], next_copy["plan_id"],
                             next_copy["revision"], key)
        self.assertEqual(json.loads(Path(old["path"]).read_bytes()), [[8, 5, 1]])

    def test_strict_ui_read_only_backend_and_selected_input_are_checked_before_native_start(self):
        from kompas_mcp24.native_inspection import InspectionBackend
        old = self.interrupt()
        for metadata in ({"ui_only": True, "policy": {"readers": ["api", "ui_properties"]}},
                         {"policy": {"readers": ["image"]}}):
            self.expect_code("ui_unavailable", self.recover, old, metadata=metadata)
        self.expect_code("invalid_argument", self.recover, old, path=str(self.original))
        readonly = Workflow(self.state, InspectionBackend(self.workspace))
        self.expect_code("read_only", readonly.document, "recover", document_id=old["document_id"])
        self.start.assert_not_called()
        recovered = self.recover(old, metadata={"policy": {"writers": [], "readers": ["api"]}})
        self.assertEqual(recovered["policy"]["writers"], [])
        self.assertEqual(recovered["policy"]["readers"], ["api"])
        independent = {"view": "main", "frame": "view_mm", "operations": [
            {"id": "fresh", "op": "circle", "center": [4, 4], "radius": 3}]}
        plan = self.flow.plan(recovered["document_id"], independent)
        response = self.flow.apply(recovered["document_id"], plan["plan_id"], plan["revision"], "read-only")
        self.assertEqual(response["operations"][0]["write_status"], "not_applied")
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 2)

    def test_latest_plan_restriction_survives_recovery_and_cannot_be_widened(self):
        old = self.interrupt()
        self.flow.plan(old["document_id"], PLAN, policy={"ui_only": True})
        self.expect_code("ui_unavailable", self.recover, old, metadata={"policy": {"readers": ["api"]}})
        self.start.assert_not_called()

    def test_foreign_running_process_blocks_ownership_until_it_has_left(self):
        old = self.interrupt()
        class Occupied:
            def pids(self):
                return {998}
        def start():
            if occupied:
                return WindowsPort.claim(Occupied())
            return self.port
        occupied = True
        self.start.side_effect = start
        self.expect_code("kompas_busy", self.recover, old)
        self.assertIsNotNone(self.flow.journal.load(old["document_id"])["intent"])
        self.assertEqual(len(self.port.Documents), 0)
        occupied = False
        recovered = self.recover(old)
        self.assertEqual(recovered["bindings"]["wire"]["ref"], "402")
