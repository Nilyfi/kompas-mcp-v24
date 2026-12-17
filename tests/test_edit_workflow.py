"""Checked edit through the public Python workflow using independent model snapshots."""

import copy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from kompas_mcp24 import remote_element, tool_registry
from kompas_mcp24.common import CadError, digest
from kompas_mcp24.logical_views import Projection, SHEET
from kompas_mcp24.native import NativeBackend
from kompas_mcp24.native_shared import SharedBackend
from kompas_mcp24.workflow import Workflow
from kompas_mcp24.workflow_observations import read_snapshot, scope
from test_native import TestPort
from test_native_shared import Document, Documents
from test_remote_element import _NumerationGroup, _Port as RemotePort
from test_shared_workflow import SharedFixture


class EditPort(SharedFixture):
    def __init__(self, root):
        super().__init__()
        self.workspace = root
        self.writes = 0
        self.effect = None

    def capabilities(self):
        return {**super().capabilities(), **tool_registry.capabilities()}

    def open_document(self, path, create, metadata):
        return super().open_document(str(path), create, metadata)

    def snapshot(self, doc):
        return {**super().snapshot(doc), "views": doc["views"]}

    def create(self, doc, op, bindings):
        ref = "41"
        self.docs[doc["path"]][ref] = {"view": op["view"], "properties": dict(op["expected"], layer=7)}
        return ref

    def edit_checked(self, doc, ref, op, bindings, expected_scope, guard):
        before = read_snapshot(self, doc, {"readers": ["api"]})
        if digest(scope(before)) != expected_scope:
            raise CadError("stale_revision", "The drawing changed before the write",
                           {"phase": "before_write", "write_status": "not_applied"})
        guard()
        self.writes += 1
        props = self.docs[doc["path"]][ref]["properties"]
        props.update(copy.deepcopy(op["params"]))
        if self.effect == "crash":
            raise KeyboardInterrupt
        if self.effect == "foreign_write":
            self.docs[doc["path"]]["99"] = copy.deepcopy(self.docs[doc["path"]][ref])
        if self.effect == "bad_readback":
            props["text_under_shelf"] = "wrong"
        if self.effect == "wrong_ref":
            return "42"
        return ref


class EditWorkflowTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.port = EditPort(self.root)
        self.flow = Workflow(self.root / "state", self.port)
        self.doc = self.flow.document("create", self.root / "working.cdw")
        self.document_id = self.doc["document_id"]
        self.plan = self.flow.plan(self.document_id, {"view": "main", "frame": "view_mm", "operations": [{
            "id": "label", "op": "leader", "shelf": [8, 7], "branches": [[[2, 3]]],
            "text_on_shelf": "A", "text_under_shelf": "old", "arrow_type": "arrow",
        }]})
        args = self.document_id, self.plan["plan_id"], self.plan["revision"], "create"
        self.revision = self.flow.apply(*args)["revision"]

    def edit(self, parameters=None, *, key="edit", expected=None, operation="leader", ref="41"):
        if parameters is None:
            parameters = {"shelf": [10, 7], "text_under_shelf": "new"}
        return self.flow.edit(self.document_id, ref, operation, parameters, expected or self.revision, key)

    def error(self, code, fn):
        with self.assertRaises(CadError) as caught:
            fn()
        self.assertEqual(caught.exception.code, code)

    def test_partial_patch_updates_latest_verification_and_checkpoint(self):
        result = self.edit()
        self.assertEqual((result["status"], result["write_status"], result["object_ref"]),
                         ("verified", "applied", "41"), result)
        self.assertNotEqual(result["revision"], self.revision)
        self.assertNotEqual(result["plan_id"], self.plan["plan_id"])
        self.assertEqual(result["properties"]["shelf"], [10, 7])
        self.assertEqual(result["properties"]["text_on_shelf"], "A")
        self.assertEqual(result["properties"]["layer"], 7)
        self.assertEqual(self.flow.inspect(self.document_id, ["label"])["objects"]["label"]["status"], "verified")
        state = self.flow.journal.load(self.document_id)
        self.assertEqual(state["plans"][self.plan["plan_id"]]["plan"]["operations"][0]["params"]["shelf"], [8, 7])
        dest = self.root / "checkpoint.cdw"
        self.flow.checkpoint(self.document_id, str(dest), result["revision"])
        copy_doc = self.flow.document("open", dest)
        self.assertEqual(copy_doc["bindings"]["label"]["status"], "verified")
        self.error("idempotency_conflict", lambda: self.flow.edit(
            copy_doc["document_id"], "41", "leader", {"shelf": [11, 7]}, copy_doc["revision"], "edit"))

    def test_retry_after_lost_write_reply_never_writes_again(self):
        self.port.effect = "crash"
        with self.assertRaises(KeyboardInterrupt):
            self.edit()
        self.port.effect = None
        recovered = self.edit()
        self.assertEqual(recovered["status"], "verified", recovered)
        self.assertEqual(self.edit()["revision"], recovered["revision"])
        self.assertEqual(self.port.writes, 1)
        self.error("idempotency_conflict", lambda: self.edit({"shelf": [88, 7]}))

    def test_wrong_ref_stale_revision_and_unsupported_kind_do_not_write(self):
        self.error("unknown_target", lambda: self.edit(ref="label"))
        self.error("stale_revision", lambda: self.edit(expected="old"))
        self.error("unsupported_edit", lambda: self.edit(operation="circle"))
        self.error("unknown_parameters", lambda: self.edit({"shelf_length_mm": 42}))
        self.assertEqual(self.port.writes, 0)

    def test_other_object_added_during_write_is_not_accepted(self):
        self.port.effect = "foreign_write"
        result = self.edit()
        self.assertEqual(result["write_status"], "unknown")
        self.assertEqual(result["delta"]["added"], ["99"])
        self.error("recovery_required", lambda: self.edit(key="next", expected=result["revision"]))
        self.error("writer_busy", lambda: self.flow.checkpoint(self.document_id, str(self.root / "copy.cdw"), result["revision"]))
        self.assertEqual(self.port.writes, 1)

    def test_exact_ref_wrong_readback_does_not_revise_plan(self):
        self.port.effect = "bad_readback"
        result = self.edit()
        self.assertEqual(result["status"], "mismatch")
        self.assertEqual(result["properties"]["text_under_shelf"], "wrong")
        self.assertEqual(result["plan_id"], self.plan["plan_id"])

    def test_wrong_writer_ref_cannot_claim_a_correct_looking_target(self):
        self.port.effect = "wrong_ref"
        result = self.edit()
        self.assertEqual(result["write_status"], "unknown")
        self.assertEqual(result["plan_id"], self.plan["plan_id"])
        self.assertEqual(self.edit()["write_status"], "unknown")
        self.assertEqual(self.port.writes, 1)

    def test_revision_of_latest_plan_retains_its_unedited_expectations(self):
        latest = self.flow.plan(self.document_id, {"view": "main", "frame": "view_mm", "operations": [{
            "id": "label", "op": "leader", "shelf": [8, 7], "branches": [[[2, 3]]],
            "text_on_shelf": "B", "text_under_shelf": "old",
        }]})
        changed = self.edit({"text_under_shelf": "new"})
        self.assertEqual(changed["status"], "verified", changed)
        self.assertNotEqual(changed["plan_id"], latest["plan_id"])
        checked = self.flow.inspect(self.document_id, ["label"])["objects"]["label"]["verification"]
        self.assertEqual(checked["properties"]["text_under_shelf"]["status"], "verified")
        self.assertEqual(checked["properties"]["text_on_shelf"]["expected"], "B")
        self.assertEqual(checked["properties"]["text_on_shelf"]["status"], "mismatch")

    def test_no_effect_does_not_take_a_write_grant(self):
        done = self.edit({"shelf": [8, 7]})
        self.assertEqual((done["status"], done["write_status"], done["reason"]),
                         ("verified", "not_applied", "already_matches"))
        self.assertEqual(done["revision"], self.revision)
        self.assertEqual(self.port.writes, 0)

    def test_owner_document_requires_a_grant_targeted_to_this_edit(self):
        self.flow.checkpoint(self.document_id, str(self.root / "owner.cdw"), self.revision)
        self.doc = self.flow.document("attach", str(self.root / "owner.cdw"))
        self.document_id = self.doc["document_id"]
        self.revision = self.doc["revision"]
        self.error("shared_handoff_required", self.edit)
        request = self.flow.control.status()["request"]
        self.assertEqual(request["kind"], "edit")
        self.assertEqual(self.port.writes, 0)
        self.flow.control.grant(request["id"], "edit")
        self.error("shared_busy", lambda: self.edit({"text_under_shelf": "other"}, key="other"))
        self.assertEqual(self.edit()["status"], "verified")
        self.assertEqual(self.port.writes, 1)

    def test_other_journal_cannot_edit_while_a_previous_writer_is_unreconciled(self):
        other = Workflow(self.root / "other-state", self.port)
        registered = other.document("select", self.doc["path"])
        self.port.effect = "foreign_write"
        self.assertEqual(self.edit()["status"], "unknown")
        self.error("recovery_required", lambda: other.edit(registered["document_id"], "41", "leader",
                   {"shelf": [12, 7]}, registered["revision"], "other"))

    def test_replay_after_manual_edit_reports_current_revision_without_reapplying(self):
        done = self.edit()
        self.port.docs[self.doc["path"]]["41"]["properties"]["shelf"] = [13, 9]
        replay = self.edit()
        self.assertEqual((replay["status"], replay["edit_revision"]), ("stale", done["revision"]))
        self.assertNotEqual(replay["revision"], done["revision"])
        self.assertEqual(replay["properties"]["shelf"], [13, 9])
        self.assertEqual(self.port.writes, 1)


def seed_remote(doc, ref):
    kind = "remote_element"
    view = doc.view
    view.X, view.Y, view.Scale, view.Angle = 100., 120., 2., 30.
    port = RemotePort()
    params, _ = remote_element.normalize(kind, {
        "center": [5, 1], "shelf_start": [8, 7], "diameter": 10, "text": "A",
    }, Projection(SHEET, SHEET))
    remote_element.create(kind, port, view, params, {})
    raw, = port.container.RemoteElements.objects
    raw.LayerNumber = 5
    raw.Reference = ref
    raw.DrawingObjectParamType = -1
    doc.view.foreign.append(raw)
    return raw


class NativeEditTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.port = TestPort()
        self.port.foreground = lambda: 854
        self.port.child = None
        self.port.Quit = lambda: None
        self.docs = self.port.Documents = Documents()
        self.state = self.root / "state"

    def shared(self):
        owner_path = self.root / "owner.cdw"
        owner_path.write_bytes(b"owner drawing")
        owner = Document(self.docs, owner_path, 501, True)
        self.docs.append(owner)
        self.docs.active_tab = owner
        self.port.ActiveDocument = owner
        self.enterContext(patch("kompas_mcp24.native_shared.SharedPort.start", return_value=self.port))
        backend = SharedBackend(self.root)
        self.addCleanup(backend.close)
        flow = Workflow(self.state, backend)
        return flow, owner, flow.document("create", "hidden.cdw")

    def exclusive(self, first_ref):
        def opened(doc):
            self.port.ActiveDocument = doc
            seed_remote(doc, first_ref)
            return doc

        self.docs.open_hook = opened
        backend = NativeBackend(self.root, trial=True)
        self.enterContext(patch("kompas_mcp24.native.WindowsPort.start", return_value=self.port))
        self.addCleanup(backend.close)
        return Workflow(self.state, backend)

    def test_shared_background_patch_preserves_owner_and_physical_view(self):
        flow, owner, descriptor = self.shared()
        owner_remote = seed_remote(owner, 77)
        background = seed_remote(self.docs.issued[-1], 77)
        doc_id = descriptor["document_id"]
        revision = flow.inspect(doc_id)["revision"]
        # A background object is addressed by its document, view and native ref.
        # Its update must not depend on which application the user brings forward.
        self.port.foreground = lambda: self.fail("A private edit queried the foreground window")
        result = flow.edit(doc_id, "77", "remote_element",
                           {"shelf_start": [10, 9], "shelf_direction": "left", "diameter": 12},
                           revision, "rotate-shelf")
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["properties"]["shelf_start"], [10, 9])
        self.assertEqual(result["properties"]["shelf_angle_deg"], 150.)
        self.assertEqual(result["properties"]["radius"], 6.)
        self.assertEqual((background.ShelfX, background.ShelfY, background.Radius), (10, 9, 12))
        self.assertEqual(background.updates, 2)
        self.assertEqual((owner_remote.ShelfX, owner_remote.ShelfY, owner_remote.updates), (8, 7, 1))
        self.assertIs(self.docs.active_tab, owner)
        self.assertIsNone(flow.control.status()["request"])

    def test_attached_write_restores_owner_coordinate_matrix(self):
        flow, owner, _ = self.shared()
        remote = seed_remote(owner, 77)
        doc = flow.document("attach", str(owner.PathName))
        args = doc["document_id"], "77", "remote_element", {"shelf_start": [10, 9]}, doc["revision"], "owner"
        with self.assertRaises(CadError) as caught:
            flow.edit(*args)
        self.assertEqual(caught.exception.code, "shared_handoff_required")
        request = flow.control.status()["request"]
        flow.control.grant(request["id"], "edit")
        result = flow.edit(*args)
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual((remote.DrawingObjectParamType, remote.updates), (-1, 2))

    def test_session_grant_covers_native_edits_of_attached_object(self):
        flow, owner, _ = self.shared()
        remote = seed_remote(owner, 77)
        doc = flow.document("attach", str(owner.PathName))
        flow.control.grant_session(doc["edit_access"]["target_id"])
        first = flow.edit(doc["document_id"], "77", "remote_element", {"shelf_start": [10, 9]},
                          doc["revision"], "first")
        second = flow.edit(doc["document_id"], "77", "remote_element", {"shelf_start": [12, 7]},
                           first["revision"], "second")
        self.assertEqual([first["status"], second["status"]], ["verified", "verified"])
        self.assertEqual((remote.ShelfX, remote.ShelfY), (12, 7))
        self.assertEqual(flow.control.status()["window_owner"], "human")

    def test_busy_native_editor_leaves_session_consent_available_for_an_in_place_retry(self):
        flow, owner, _ = self.shared()
        remote = seed_remote(owner, 77)
        doc = flow.document("attach", str(owner.PathName))
        flow.control.grant_session(doc["edit_access"]["target_id"])
        args = doc["document_id"], "77", "remote_element", {"shelf_start": [10, 9]}, doc["revision"], "after-idle"
        owner.IsActiveProcessRunning = True
        with self.assertRaises(CadError) as caught:
            flow.edit(*args)
        self.assertEqual(caught.exception.code, "kompas_busy")
        self.assertEqual(remote.updates, 1)
        owner.IsActiveProcessRunning = False
        self.assertEqual(flow.edit(*args)["status"], "verified")

    def test_remote_automatic_text_is_controlled_by_cad_after_mode_switch(self):
        flow, _, descriptor = self.shared()
        doc = self.docs.issued[-1]
        remote = seed_remote(doc, 77)
        group = _NumerationGroup()
        doc.view.Parent = SimpleNamespace(NumericGroup=lambda name: group if name == group.Name else None)
        doc_id = descriptor["document_id"]
        revision = flow.inspect(doc_id)["revision"]
        result = flow.edit(doc_id, "77", "remote_element", {"auto_sorted": True}, revision, "automatic")
        self.assertEqual(result["status"], "verified", result)
        self.assertIs(result["properties"]["auto_sorted"], True)
        self.assertEqual(remote.TextUp.Str, "assigned by KOMPAS")

    def test_native_preflight_refuses_revision_change_after_workflow_read(self):
        flow, _, descriptor = self.shared()
        remote = seed_remote(self.docs.issued[-1], 77)
        doc_id = descriptor["document_id"]
        revision = flow.inspect(doc_id)["revision"]
        checked = flow.backend.edit_checked

        def moved_after_read(*args):
            remote.ShelfX = 99
            return checked(*args)

        with patch.object(flow.backend, "edit_checked", side_effect=moved_after_read):
            result = flow.edit(doc_id, "77", "remote_element", {"shelf_start": [10, 9]}, revision, "late")
        self.assertEqual((result["status"], result["write_status"]), ("stale_revision", "not_applied"))
        self.assertEqual((remote.ShelfX, remote.ShelfY, remote.updates), (99, 7, 1))
        self.assertEqual(result["properties"]["shelf_start"], [99, 7])

    def test_recovery_opens_saved_copy_and_reserves_old_edit_key(self):
        flow = self.exclusive(77)
        doc = flow.document("create", "source.cdw")
        doc_id = doc["document_id"]
        checked = flow.backend.edit_checked

        def lose_reply(*args):
            checked(*args)
            raise KeyboardInterrupt

        with patch.object(flow.backend, "edit_checked", side_effect=lose_reply), self.assertRaises(KeyboardInterrupt):
            flow.edit(doc_id, "77", "remote_element", {"shelf_start": [10, 9]}, doc["revision"], "old-key")
        flow.backend.close()
        fresh = self.exclusive(88)
        recovered = fresh.document("recover", document_id=doc_id)
        self.assertNotEqual(recovered["document_id"], doc_id)
        self.assertEqual(recovered["recovery"]["edit"]["previous_write_status"], "unknown")
        self.assertEqual(recovered["recovery"]["edit"]["prior_value_candidates"], ["88"])
        with self.assertRaises(CadError) as caught:
            fresh.edit(recovered["document_id"], "88", "remote_element", {"shelf_start": [10, 9]},
                       recovered["revision"], "old-key")
        self.assertEqual(caught.exception.code, "idempotency_conflict")
        self.assertEqual(fresh.journal.load(doc_id)["edit_intent"]["ref"], "77")
