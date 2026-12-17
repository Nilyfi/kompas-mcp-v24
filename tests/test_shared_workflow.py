"""Public workflow behavior for a background drawing and an explicitly shared drawing."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from kompas_mcp24.common import CadError
from kompas_mcp24.workflow import Workflow
from test_workflow import FixtureBackend, circle


class SharedFixture(FixtureBackend):
    mode = "shared"

    def open_document(self, path, create, metadata):
        doc = FixtureBackend.open_document_ui(self, path, create, metadata)
        return {**doc, "shared_document": metadata.get("shared_document", False),
                "sheets": [{"number": 1, "name": "Лист 1"}]}

    open_document_ui = None

    def snapshot(self, doc):
        return {**super().snapshot(doc), "scope_complete": True, "sheets": doc["sheets"]}

    def prepare_ui(self, doc):
        pass

    def create_checked(self, doc, op, bindings, expected_scope):
        from kompas_mcp24.common import digest
        from kompas_mcp24.workflow_observations import scope, read_snapshot
        fresh = read_snapshot(self, doc, {"readers":["api"]})
        if digest(scope(fresh)) != expected_scope:
            raise CadError("stale_revision", "Target changed", {"phase":"before_write","write_status":"not_applied"})
        return self.create(doc, op, bindings)


class SharedWorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.backend = SharedFixture()
        self.flow = Workflow(self.root / "state", self.backend)

    def document(self, action):
        path = self.root / ("drawing-" + action + ".fixture")
        if action == "attach":
            path.write_text("{}", encoding="utf-8")
        return self.flow.document(action, str(path))

    def request(self, doc, ops=None, policy=None):
        p = self.flow.plan(doc["document_id"], {"view":"main", "frame":"view_mm",
                                               "operations":ops or [circle()]}, policy)
        return (doc["document_id"], p["plan_id"], p["revision"], "group-key")

    def expect(self, code, fn, *args):
        with self.assertRaises(CadError) as caught:
            fn(*args)
        self.assertEqual(caught.exception.code, code, caught.exception)

    def test_first_native_entity_may_update_the_value_of_the_same_linked_scale(self):
        for after, status in (
                ("^(#3~1:1)brackets=0;param=1;type=view;viewName=2;~", "verified"),
                ("^(#3~1:1)brackets=0;param=1;type=view;viewName=7;~", "stale_revision"),
                ("^(#3~7:1)brackets=0;param=1;type=view;viewName=2;~", "stale_revision"),
                ("1:1", "stale_revision")):
            with self.subTest(after=after), TemporaryDirectory() as tmp:
                worker = SharedFixture()
                base = worker.snapshot
                before = "^(#0~)brackets=0;param=1;type=view;viewName=2;~"
                def snapshot(desc):
                    vals = base(desc)
                    return {**vals,"source":"kompas_api7", "sheets":[{**desc["sheets"][0], "layout":{
                        "stamp_cells":{"6":after if worker.create_count else before}}}]}
                worker.snapshot = snapshot
                flow=Workflow(Path(tmp)/"state",worker)
                d=flow.document("create",str(Path(tmp)/"scale.fixture"))
                p=flow.plan(d["document_id"],{"view":"main","frame":"view_mm","operations":[circle()]})
                result=flow.apply(d["document_id"],p["plan_id"],p["revision"],"first")
                self.assertEqual(result["operations"][0]["status"],status,result)

    def grant(self, kind):
        request = self.flow.control.status()["request"]
        self.assertEqual(request["kind"], kind)
        self.flow.control.grant(request["id"], kind)

    def test_background_draws_without_grant_and_pause_stops_at_next_object(self):
        doc = self.document("create")
        args = self.request(doc,[circle("first"),circle("second")])
        create = self.backend.create
        def interrupt(*parts):
            ref = create(*parts)
            self.flow.control.pause()
            return ref
        self.backend.create = interrupt
        self.expect("shared_paused", self.flow.apply, *args)
        self.assertEqual(self.backend.create_count, 1)
        self.backend.create = create
        self.flow.control.resume()
        self.assertEqual(self.flow.apply(*args)["status"], "verified")
        self.assertEqual(self.backend.create_count, 2)

    def test_shared_group_waits_once_for_human_and_replay_does_not_write(self):
        doc = self.document("attach")
        self.assertIs(doc["shared_document"], True)
        args = self.request(doc,[circle("first"),circle("second")])
        self.expect("shared_handoff_required", self.flow.apply,*args)
        self.assertEqual(self.backend.create_count, 0)
        self.grant("edit")
        self.assertEqual(self.flow.apply(*args)["status"], "verified")
        self.assertEqual(self.flow.apply(*args)["status"], "verified")
        self.assertEqual(self.backend.create_count, 2)

    def test_manual_change_after_handoff_invalidates_it_before_write(self):
        doc = self.document("attach")
        args = self.request(doc)
        self.expect("shared_handoff_required", self.flow.apply,*args)
        self.grant("edit")
        self.backend.docs[doc["path"]]["manual"] = {"view":"main","properties":{"native_type":"circle","radius":7}}
        self.expect("stale_revision", self.flow.apply,*args)
        self.assertEqual(self.backend.create_count, 0)
        self.assertNotEqual((self.flow.control.status().get("request") or {}).get("state"), "granted")

    def test_busy_owner_command_can_be_retried_with_the_existing_grant(self):
        doc = self.document("attach")
        args = self.request(doc)
        self.expect("shared_handoff_required", self.flow.apply, *args)
        self.grant("edit")
        def busy(descriptor):
            raise CadError("kompas_busy", "Команда активна.")
        self.backend.prepare_edit = busy
        self.expect("kompas_busy", self.flow.apply, *args)
        self.assertEqual(self.flow.control.status()["request"]["state"], "granted")
        self.assertEqual(self.backend.create_count, 0)
        del self.backend.prepare_edit
        self.assertEqual(self.flow.apply(*args)["status"], "verified")

    def test_revoking_session_in_a_group_stops_the_next_object(self):
        doc = self.document("attach")
        permission = self.flow.control.grant_session(doc["edit_access"]["target_id"])["edit_session"]
        args = self.request(doc, [circle("first"), circle("second")])
        create = self.backend.create
        def revoke_after_first(*parts):
            ref = create(*parts)
            self.flow.control.revoke_session(permission["id"])
            return ref
        self.backend.create = revoke_after_first
        self.expect("shared_stale", self.flow.apply, *args)
        self.assertEqual(self.backend.create_count, 1)
        self.backend.create = create
        self.expect("shared_handoff_required", self.flow.apply, *args)
        self.grant("edit")
        self.assertEqual(self.flow.apply(*args)["status"], "verified")
        self.assertEqual(self.backend.create_count, 2)

    def test_one_document_grant_covers_separate_groups_across_revisions_and_stops_on_revoke(self):
        doc = self.document("attach")
        control = self.flow.control
        target = doc["edit_access"]["target_id"]
        self.assertFalse(doc["edit_access"]["allowed"])
        first = self.request(doc, [circle("one")])
        self.expect("shared_handoff_required", self.flow.apply, *first)
        grant = control.grant_session(target)["edit_session"]
        self.assertEqual(self.flow.apply(*first)["status"], "verified")
        second = (*self.request(doc, [circle("two")])[:3], "second")
        self.backend.docs[doc["path"]]["human"] = {
            "view": "main", "properties": {"native_type": "circle", "radius": 7}}
        self.expect("stale_revision", self.flow.apply, *second)
        second = (*self.request(doc, [circle("two")])[:3], "second-current")
        self.assertEqual(self.flow.apply(*second)["status"], "verified")
        self.assertEqual(self.flow.apply(*second)["status"], "verified")
        self.assertEqual(self.backend.create_count, 2)
        self.assertTrue(self.flow.document("status", document_id=doc["document_id"])["edit_access"]["allowed"])
        control.revoke_session(grant["id"])
        third = (*self.request(doc, [circle("three")])[:3], "third")
        self.expect("shared_handoff_required", self.flow.apply, *third)
        self.assertEqual(self.backend.create_count, 2)

    def test_uncertain_first_write_stops_the_group_and_retires_session_consent(self):
        doc = self.document("attach")
        self.flow.control.grant_session(doc["edit_access"]["target_id"])
        args = self.request(doc, [circle("first"), circle("second")])
        self.backend.next_effect = "foreign"
        result = self.flow.apply(*args)
        first, second = result["operations"]
        self.assertEqual(first["write_status"], "unknown")
        self.assertEqual(second["write_status"], "not_applied")
        self.assertEqual(self.backend.create_count, 1)
        status = self.flow.control.status()
        self.assertEqual(status["request"]["state"], "uncertain")
        self.assertIsNone(status["edit_session"])

    def test_native_dispatch_detects_an_edit_between_workflow_read_and_sta_write(self):
        doc = self.document("attach")
        args = self.request(doc)
        self.expect("shared_handoff_required", self.flow.apply,*args)
        self.grant("edit")
        checked = self.backend.create_checked
        def edit_before_dispatch(*parts):
            self.backend.docs[doc["path"]]["manual"] = {"view":"main","properties":{"native_type":"circle","radius":7}}
            return checked(*parts)
        self.backend.create_checked = edit_before_dispatch
        result = self.flow.apply(*args)["operations"][0]
        self.assertEqual((result["status"], result["write_status"]), ("stale_revision","not_applied"))
        self.assertEqual(self.backend.create_count, 0)

    def test_window_handoff_and_late_receipt_use_a_single_ui_ticket(self):
        doc = self.document("create")
        args = self.request(doc,policy={"writers":["ui"],"readers":["api","ui_properties"]})
        self.expect("shared_handoff_required",self.flow.apply,*args)
        self.assertEqual(self.backend.create_count,0)
        self.grant("ui")
        result = self.flow.apply(*args)
        self.assertEqual(result["status"], "ui_required")
        self.assertEqual(self.flow.apply(*args)["token"], result["token"])
        self.assertNotIn("control_fence", result["step"])
        step = result["step"]
        self.backend.install(doc,{"view":"main","params":{"center":[0,0],"radius":2,"style":"Основная"}}, "my-circle")
        receipt = {k:step[k] for k in ("document_id","instance","view")}
        receipt.update(object_ref="my-circle", phase="post_selection", observations=[])
        done = self.flow.resume(result["token"],receipt)
        self.assertEqual(done["status"], "verified", done)
        self.assertNotEqual(self.flow.control.status()["window_owner"], "assistant")

    def test_hidden_target_reports_the_needed_visible_copy_before_requesting_the_mouse(self):
        get_doc = self.backend.open_document
        self.backend.open_document = lambda *args: {**get_doc(*args),"visible":False}
        doc = self.document("create")
        args = self.request(doc,policy={"writers":["ui"],"readers":["api","ui_properties"]})
        self.expect("ui_target_hidden",self.flow.apply,*args)
        self.assertIsNone(self.flow.control.status()["request"])

    def test_clicking_the_panel_can_be_followed_by_selecting_the_cad_tab_with_the_same_grant(self):
        doc = self.document("create")
        args = self.request(doc,policy={"writers":["ui"],"readers":["api","ui_properties"]})
        self.expect("shared_handoff_required",self.flow.apply,*args)
        self.grant("ui")
        def inactive(_doc):
            raise CadError("ui_target_inactive","Select the drawing tab.")
        self.backend.prepare_ui = inactive
        self.expect("ui_target_inactive",self.flow.apply,*args)
        self.assertEqual(self.flow.control.status()["request"]["state"],"granted")
        self.backend.prepare_ui = lambda _doc: None
        self.assertEqual(self.flow.apply(*args)["status"],"ui_required")

    def test_shared_policy_cannot_open_attached_document_through_api_when_forbidden(self):
        self.expect("ui_unavailable", self.flow.document,"attach",str(self.root/"not-used.cdw"),
                    None,{"ui_only":True})
