"""Regression cases from the independent review; all documents are private fixtures."""
import tempfile
import unittest
from pathlib import Path

from kompas_mcp24.common import CadError
from kompas_mcp24.workflow import Workflow
from test_workflow import FixtureBackend, circle


class ReviewWorkflowTests(unittest.TestCase):
    def setup_drawing(self, backend=None, metadata=None):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        backend = backend or FixtureBackend()
        flow = Workflow(root / "journal", backend)
        path = str(root / "drawing.fixture")
        doc = flow.document("create", path, metadata=metadata)
        return backend, flow, path, doc["document_id"]

    @staticmethod
    def plan(flow, key, ops=None, **fields):
        return flow.plan(key, {"view":"main", "frame":"view_mm", "operations":ops or [circle()], **fields})

    def test_inspect_reads_actual_binding_against_latest_plan(self):
        backend, flow, path, key = self.setup_drawing()
        old = self.plan(flow,key)
        flow.apply(key,old["plan_id"],old["revision"],"original")
        revised = self.plan(flow,key,[circle(radius=3), circle("next", group="next")])
        conflict = flow.apply(key,revised["plan_id"],revised["revision"],"new-spec")
        self.assertEqual(conflict["status"],"conflicting_binding")
        result = flow.inspect(key, ["wire","next"])
        self.assertEqual(result["plan_id"], revised["plan_id"])
        wire = result["objects"]["wire"]
        self.assertNotEqual(wire["status"], "verified")
        evidence = wire["verification"]["properties"]["radius"]
        self.assertEqual((evidence["expected"],evidence["observed"],evidence["status"]), (3,2,"mismatch"))
        self.assertNotEqual(result["objects"]["next"]["status"], "verified")
        self.assertEqual(backend.create_count, 1)
        # A conflicted new plan must not rewrite the old operation or its idempotency key.
        self.assertEqual(flow.apply(key,old["plan_id"],old["revision"],"original")["status"],"verified")

    def test_strict_ui_and_explicit_policy_intersect_before_open_and_status(self):
        backend = FixtureBackend()
        backend.ui_only = True
        policy = {"writers":["ui"],"readers":["api","ui_properties"]}
        _, flow, _, key = self.setup_drawing(backend, {"ui_only":True,"policy":policy})
        self.assertNotIn("api",flow.document("status",document_id=key)["policy"]["readers"])
        backend2, flow2, _, key2 = self.setup_drawing()
        backend2.ui_only = True
        status=flow2.document("status",document_id=key2,metadata={"ui_only":True,"policy":policy})
        self.assertNotIn("api",status["policy"]["readers"])

    def setup_panel(self):
        backend, flow, path, key = self.setup_drawing()
        backend.missing.add("radius")
        plan = self.plan(flow,key)
        ask = flow.apply(key,plan["plan_id"],plan["revision"],"create")
        self.assertEqual(ask["step"]["action"], "inspect")
        receipt = {"document_id":key,"instance":ask["step"]["instance"],"view":"main",
                   "object_ref":"ref-1","phase":"post_selection","revision":ask["step"]["revision"]}
        observation = {"property":"radius","observed":2,"phase":"post_selection","channel":"ui_properties",
                       "field":"Радиус","reselected":True,"precision":0.001,"units":"mm",
                       "evidence_ref":"panel-after-selection"}
        return backend, flow, path, key, ask, receipt, observation

    def test_observation_cannot_override_its_own_phase_revision_units_or_frame(self):
        for override in ({"phase":"command_input"}, {"revision":"old"}, {"units":"inch"},
                         {"frame":"screen_px"}, {"instance":"other"}, {"operation":"unrelated"}):
            with self.subTest(override=override):
                backend, flow, path, _, ask, receipt, observation = self.setup_panel()
                backend.docs[path]["ref-1"]["properties"]["radius"] = 12
                receipt["observations"] = [{**observation, **override}]
                result = flow.resume(ask["token"],receipt)
                self.assertNotEqual(result["status"], "verified")
                self.assertEqual(backend.create_count,1)

    def test_ui_create_ticket_revision_is_not_a_post_creation_measurement_revision(self):
        backend, flow, _, key = self.setup_drawing()
        backend.missing.add("radius")
        plan = flow.plan(key, {"view":"main","frame":"view_mm","operations":[circle()]},
                         {"writers":["ui"],"readers":["api","ui_properties"]})
        ask = flow.apply(key,plan["plan_id"],plan["revision"],"ui-create")
        step = ask["step"]
        self.assertEqual(step["action"], "create")
        receipt = {k:step[k] for k in ("document_id","instance","view","revision")}
        receipt.update(phase="post_selection",object_ref="panel-circle",observations=[{
            "property":"radius","channel":"ui_properties","observed":2,"reselected":True,"field":"radius",
            "precision":.001,"evidence_ref":"old-panel","revision":step["revision"]}])
        result = flow.resume(step["token"],receipt)
        self.assertNotEqual(result["revision"], step["revision"])
        self.assertNotEqual(result["status"], "verified")

    def test_panel_is_not_carried_across_unattributed_revision_change(self):
        backend, flow, path, key, ask, receipt, observation = self.setup_panel()
        receipt["observations"] = [observation]
        self.assertEqual(flow.resume(ask["token"],receipt)["status"], "verified")
        # Editing a property unreadable via API is visible only via the global modification stamp.
        backend.docs[path]["ref-1"]["properties"]["radius"] = 3
        original = backend.snapshot
        backend.snapshot = lambda doc: {**original(doc), "change_stamp": "manual edit"}
        result=flow.inspect(key,["wire"])
        self.assertNotEqual(result["objects"]["wire"]["verification"]["properties"]["radius"]["status"], "verified")

    def test_reselecting_a_support_releases_its_whole_dependency_chain_in_the_same_group(self):
        backend, flow, _, key = self.setup_drawing()
        snapshot = backend.snapshot
        def partial(doc):
            snap = snapshot(doc)
            ref = snap["objects"].get("ref-1")
            if ref:
                ref["properties"].pop("radius", None)
            return snap
        backend.snapshot = partial
        ops = [circle("support"), circle("a", depends_on=["support"]), circle("b", depends_on=["a"])]
        p = self.plan(flow,key,ops)
        result = flow.apply(key,p["plan_id"],p["revision"],"chain")
        for _ in range(5):
            if result["status"] != "ui_required":
                break
            step = result["step"]
            self.assertEqual((step["operation"], step["action"]), ("support", "inspect"))
            receipt = {k:step[k] for k in ("document_id","instance","view","object_ref","revision")}
            receipt.update(phase="post_selection", observations=[{"channel":"ui_properties","property":"radius",
                "observed":2,"reselected":True,"field":"radius","precision":.001,"evidence_ref":step["token"]}])
            result = flow.resume(step["token"],receipt)
        self.assertEqual(result["status"], "verified", [(i["id"], i["status"]) for i in result["operations"]])
        self.assertEqual(backend.create_count, 3)

    def test_group_reselects_earlier_panel_without_repeating_completed_writes(self):
        backend, flow, _, key=self.setup_drawing()
        backend.missing.add("radius")
        p=self.plan(flow,key,[circle("first"),circle("second",depends_on=["first"])])
        result=flow.apply(key,p["plan_id"],p["revision"],"two")
        steps=[]
        for _ in range(4):
            if result["status"] != "ui_required":
                break
            step=result["step"]
            self.assertEqual(step["action"],"inspect")
            steps.append(step["operation"])
            receipt={k:step[k] for k in ("document_id","instance","view","object_ref","revision")}
            receipt.update(phase="post_selection",observations=[{"channel":"ui_properties","property":"radius",
                 "field":"Радиус","precision":.001,"reselected":True,"observed":2,"evidence_ref":step["token"]}])
            result=flow.resume(step["token"],receipt)
        self.assertEqual(steps,["first","second","first"])
        self.assertEqual(result["status"],"verified")
        self.assertEqual(backend.create_count,2)

    def test_simulator_publication_conflict_cannot_adopt_a_manual_matching_circle(self):
        backend, flow, _, key = self.setup_drawing()
        def external_edit(doc, op, bindings):
            backend.install(doc, op, "external-circle")
            raise CadError("write_conflict", "Concurrent save", {"write_status":"not_applied"})
        backend.create = external_edit
        plan=self.plan(flow,key)
        result=flow.apply(key,plan["plan_id"],plan["revision"],"publish")
        self.assertEqual(result["operations"][0]["status"],"write_conflict")
        self.assertNotEqual(result["operations"][0]["write_status"],"applied")
        self.assertFalse(result["operations"][0].get("ref"))

    def test_ui_can_measure_only_new_object_without_waiving_neighbour_coverage(self):
        backend, flow, path, key = self.setup_drawing()
        read = backend.snapshot
        backend.missing.add("radius")
        def localized(doc):
            snapshot = read(doc)
            missing = list(snapshot["objects"])
            return {**snapshot, "scope_complete":not missing, "coverage_localized":True,
                    "unobserved_refs":missing, "warnings":[{"object_ref":r,"property":"radius"} for r in missing]}
        backend.snapshot = localized
        baseline = flow.document("status",document_id=key)
        plan = self.plan(flow,key)
        result = flow.apply(key,plan["plan_id"],baseline["revision"],"new-object")
        self.assertEqual(result["status"],"ui_required", result)
        step=result["step"]
        self.assertEqual(step["action"],"inspect")
        receipt={k:step[k] for k in ("document_id","instance","view","object_ref")}
        receipt.update(phase="post_selection",observations=[{"channel":"ui_properties","property":"radius",
            "field":"Радиус","precision":0.001,"reselected":True,"observed":2,"evidence_ref":"current-panel"}])
        # A read-only return for the identified new object can settle what it measured.
        completed = flow.resume(result["token"],receipt)
        self.assertEqual(completed["operations"][0]["verification"]["status"],"verified",completed)
        # It was not a blanket extension of scope to subsequent unrelated writes.
        foreign_plan = self.plan(flow,key,[circle("different")])
        with self.assertRaises(CadError):
            flow.apply(key,foreign_plan["plan_id"],foreign_plan["revision"],"later")
        self.assertEqual(backend.create_count,1)

    def test_incomplete_shape_can_be_archived_without_certifying_hidden_fields(self):
        backend, flow, _, key=self.setup_drawing()
        p=self.plan(flow,key)
        flow.apply(key,p["plan_id"],p["revision"],"first")
        original=backend.snapshot
        backend.snapshot=lambda doc:{**original(doc),"scope_complete":False,
            "coverage_localized":True,"unobserved_refs":["ref-1"],"warnings":[{"object_ref":"ref-1"}]}
        current=flow.inspect(key)
        with tempfile.TemporaryDirectory() as path:
            saved=flow.checkpoint(key,str(Path(path)/"test.fixture"),current["revision"])
            self.assertFalse(saved["scope_complete"])
            self.assertEqual(saved["warnings"], [{"object_ref":"ref-1"}])
            self.assertTrue(Path(saved["path"]).is_file())

    def test_checkpoint_accepts_native_save_date_but_rejects_concurrent_geometry_change(self):
        backend, flow, path, key = self.setup_drawing()
        plan = self.plan(flow, key)
        flow.apply(key, plan["plan_id"], plan["revision"], "wire")
        original_snapshot, export = backend.snapshot, backend.checkpoint
        date = [47000.]
        backend.snapshot = lambda doc: {**original_snapshot(doc), "change_stamp":date[0],
                                        "source":"kompas_api7", "modified":False}
        def save(doc, destination):
            export(doc, destination)
            date[0] += 1.
            if Path(destination).name.endswith("edited.fixture"):
                backend.docs[path]["ref-1"]["properties"]["radius"] += 1.
        backend.checkpoint = save
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            current = flow.inspect(key)
            copy = flow.checkpoint(key, str(root / "first.fixture"), current["revision"])
            self.assertTrue(Path(copy["path"]).is_file())
            with self.assertRaises(CadError) as error:
                flow.checkpoint(key, str(root / "edited.fixture"), copy["revision"])
            self.assertEqual(error.exception.code, "stale_revision")
            self.assertFalse((root / "edited.fixture").exists())

    def test_opaque_geometry_in_an_independent_view_does_not_block_main_view(self):
        backend, flow, path, key = self.setup_drawing()
        native_read = backend.snapshot
        backend.docs[path]["manual"] = {"view":"unrelated", "properties":{"native_type":"opaque"}}
        def snapshot(doc):
            return {**native_read(doc),"views":{**doc["views"],"unrelated":{"origin":[0,0],"scale":1,"angle_deg":0}},
                    "scope_complete":False,"unobserved_refs":["manual"],
                    "coverage_localized":True,"warnings":[{"object_ref":"manual"}]}
        backend.snapshot=snapshot
        current=flow.inspect(key)
        plan=self.plan(flow,key)
        result=flow.apply(key,plan["plan_id"],current["revision"],"main-only")
        self.assertEqual(result["status"],"verified",result)
        self.assertFalse(flow.inspect(key)["scope_complete"])
        self.assertIn("manual",backend.docs[path])
        # Moving the same opaque neighbour into the working view restores the guard.
        backend.docs[path]["manual"]["view"]="main"
        current=flow.inspect(key)
        second=self.plan(flow,key,[circle("other")])
        with self.assertRaises(CadError):
            flow.apply(key,second["plan_id"],current["revision"],"overlaps")
        self.assertEqual(backend.create_count,1)
