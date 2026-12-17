import copy
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from kompas_mcp24.common import CadError
from kompas_mcp24.workflow import Workflow


class FixtureBackend:
    """Only an in-memory fixture and private temporary checkpoint files."""

    mode = "offline"

    def __init__(self):
        self.docs = {}
        self.create_count = 0
        self.complete = True
        self.next_effect = None
        self.ui_only = False
        self.missing = set()

    def capabilities(self):
        fields = ("native_type", "center", "radius", "style")
        return {"circle": {"writers": ["api", "ui"],
                           "readers": {k: ["api", "ui_properties"] for k in fields},
                           "status": "simulated"}}

    def open_document(self, path, create, metadata):
        if self.ui_only:
            raise AssertionError("API open used under strict UI policy")
        return self.open_document_ui(path, create, metadata)

    def open_document_ui(self, path, create, metadata):
        if path not in self.docs:
            self.docs[path] = {} if create else json.loads(Path(path).read_text())
        return {"path": path, "mode": self.mode, "instance": "test-fixture",
                "views": {"main": {"origin": [0, 0], "scale": 1, "angle_deg": 0}}}

    def snapshot(self, doc):
        if self.ui_only:
            raise AssertionError("API read used under strict UI policy")
        return self.snapshot_ui(doc)

    def snapshot_ui(self, doc):
        objects = copy.deepcopy(self.docs[doc["path"]])
        for obj in objects.values():
            for field in self.missing:
                obj["properties"].pop(field, None)
        return {"objects": objects, "complete": self.complete, "warnings": []}

    def create(self, doc, op, bindings):
        self.create_count += 1
        ref = "ref-" + str(self.create_count)
        effect, self.next_effect = self.next_effect, None
        if effect == "fail_absent":
            raise TimeoutError("fixture timeout before creation")
        self.install(doc, op, ref)
        if effect == "foreign":
            self.install(doc, op, "manual-addition")
        if effect == "corrupt":
            self.docs[doc["path"]][ref]["properties"]["radius"] = 12
        if effect == "crash":
            raise KeyboardInterrupt  # simulate termination after durable intent
        if effect == "crash_absent":
            del self.docs[doc["path"]][ref]
            raise KeyboardInterrupt
        if effect == "lost_reply":
            raise TimeoutError("fixture timeout after creation")
        return ref

    def install(self, doc, op, ref):
        p = op["params"]
        self.docs[doc["path"]][ref] = {
            "view": op["view"],
            "properties": {k: v for k, v in p.items() if k in {"radius", "center", "style"}}
        }
        self.docs[doc["path"]][ref]["properties"]["native_type"] = "circle"

    def observe_ui(self, doc, op, bindings, receipt):
        self.install(doc, op, receipt["object_ref"])

    def render_region(self, doc, region):
        return {"mime_type": "image/svg+xml", "data": "PHN2Zy8+",
                "source": "simulated", "region": region}

    def checkpoint(self, doc, destination):
        with open(destination, "x", encoding="utf-8") as out:
            json.dump(self.docs[doc["path"]], out)


def circle(name="wire", radius=2, depends_on=(), group="default"):
    return {"id": name, "op": "circle", "center": [0, 0], "radius": radius,
            "depends_on": list(depends_on), "group": group}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.backend = FixtureBackend()
        self.flow = Workflow(self.root / "state", self.backend)
        self.path = str(self.root / "drawing.fixture")
        self.doc = self.flow.document("create", self.path)
        self.id = self.doc["document_id"]

    def plan(self, *ops, policy=None):
        return self.flow.plan(self.id, {"view": "main", "frame": "view_mm",
                                       "operations": list(ops or [circle()])}, policy)

    def apply(self, plan, key="request", revision=None, group="default"):
        return self.flow.apply(self.id, plan["plan_id"], revision or self.doc["revision"], key, group)

    def object(self, ref):
        return self.backend.docs[self.path][ref]

    def test_verified_replay_after_restart_cannot_duplicate(self):
        p = self.plan()
        first = self.apply(p)
        self.assertEqual(first["status"], "verified")
        self.assertEqual(first["operations"][0]["write_status"], "applied")
        self.flow = Workflow(self.root / "state", self.backend)
        repeat = self.apply(p)
        self.assertEqual(repeat["revision"], first["revision"])
        self.assertEqual(self.backend.create_count, 1)

    def test_key_cannot_be_reused_for_different_payload(self):
        p = self.plan()
        first = self.apply(p)
        p2 = self.plan(circle(radius=8))
        with self.assertRaises(CadError) as error:
            self.apply(p2, revision=first["revision"])
        self.assertEqual(error.exception.code, "idempotency_conflict")
        self.assertEqual(self.backend.create_count, 1)

    def test_same_path_external_edit_invalidates_revision_and_cached_verification(self):
        p = self.plan()
        first = self.apply(p)
        self.object("ref-1")["properties"]["radius"] = 8
        with self.assertRaises(CadError) as error:
            self.apply(p)
        self.assertEqual(error.exception.code, "stale_revision")
        fresh = self.flow.inspect(self.id, ["wire"])
        self.assertNotEqual(fresh["revision"], first["revision"])
        self.assertEqual(fresh["objects"]["wire"]["verification"]["status"], "mismatch")
        self.assertEqual(self.backend.create_count, 1)

    def test_interruption_after_creation_reconciles_single_new_object(self):
        p = self.plan()
        self.backend.next_effect = "crash"
        with self.assertRaises(KeyboardInterrupt):
            self.apply(p)
        self.flow = Workflow(self.root / "state", self.backend)
        result = self.apply(p)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.backend.create_count, 1)

    def test_interruption_with_unchanged_complete_snapshot_allows_retry(self):
        p = self.plan()
        self.backend.next_effect = "crash_absent"
        with self.assertRaises(KeyboardInterrupt):
            self.apply(p)
        self.assertEqual(self.apply(p)["status"], "verified")
        self.assertEqual(self.backend.create_count, 2)

    def test_timeout_after_create_recovers_without_second_write(self):
        p = self.plan()
        self.backend.next_effect = "lost_reply"
        result = self.apply(p)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.backend.create_count, 1)

    def test_preexisting_matching_object_never_claimed_as_own(self):
        self.backend.docs[self.path]["manual"] = {
            "view": "main", "properties": {"native_type": "circle", "radius": 2, "center": [0, 0]}}
        self.doc = self.flow.document("status", document_id=self.id)
        self.backend.next_effect = "fail_absent"
        p = self.plan()
        result = self.apply(p)
        self.assertEqual(result["operations"][0]["write_status"], "not_applied")
        result = self.apply(p)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(set(self.backend.docs[self.path]), {"manual", "ref-2"})

    def test_foreign_changes_and_ambiguous_outcome_block_retry_without_deletion(self):
        p = self.plan(circle(), circle("child", depends_on=["wire"]))
        self.backend.next_effect = "foreign"
        result = self.apply(p)
        self.assertNotEqual(result["status"], "verified")
        self.assertIn(result["operations"][0]["status"], {"stale_revision", "ambiguous", "unknown"})
        self.assertEqual(result["operations"][1]["status"], "blocked_dependency")
        self.apply(p)
        self.assertEqual(set(self.backend.docs[self.path]), {"ref-1", "manual-addition"})
        self.assertEqual(self.backend.create_count, 1)

    def test_observed_mismatch_stops_dependency_but_independent_group_runs(self):
        p = self.plan(circle(), circle("child", depends_on=["wire"]), circle("other", group="else"))
        self.backend.next_effect = "corrupt"
        result = self.apply(p)
        self.assertEqual(result["operations"][0]["verification"]["status"], "mismatch")
        self.assertEqual(result["operations"][1]["status"], "blocked_dependency")
        other = self.apply(p, "independent", result["revision"], "else")
        self.assertEqual(other["status"], "verified")
        self.assertEqual(self.backend.create_count, 2)

    def test_incomplete_scope_blocks_create_and_exposes_warning(self):
        self.backend.complete = False
        p = self.plan()
        with self.assertRaises(CadError) as error:
            self.apply(p)
        self.assertIn(error.exception.code, {"stale_revision", "scope_unobservable"})
        self.assertEqual(self.backend.create_count, 0)

    def test_ui_token_is_single_use_and_receipt_bound_to_document_and_view(self):
        p = self.plan(policy={"writers": ["ui"]})
        pending = self.apply(p)
        self.assertEqual(pending["status"], "ui_required")
        token = pending["token"]
        step = pending["step"]
        bad = {"document_id": self.id, "instance": step["instance"], "view": "foreign",
               "object_ref": "ui-ref", "observations": []}
        with self.assertRaises(CadError) as error:
            self.flow.resume(token, bad)
        self.assertIn(error.exception.code, {"receipt_scope", "stale_revision"})
        self.assertFalse(self.backend.docs[self.path])

    def test_ui_replay_cannot_repeat_created_object(self):
        p = self.plan(policy={"writers": ["ui"]})
        pending = self.apply(p)
        self.assertEqual(pending["token"], self.apply(p)["token"])
        receipt = {"document_id": self.id, "instance": pending["step"]["instance"],
                   "view": "main", "object_ref": "ui-ref", "observations": []}
        result = self.flow.resume(pending["token"], receipt)
        self.assertEqual(result["status"], "verified")
        with self.assertRaises(CadError):
            self.flow.resume(pending["token"], receipt)
        self.assertEqual(list(self.backend.docs[self.path]), ["ui-ref"])

    def test_ui_expiry_marks_unknown_and_releases_other_group(self):
        p = self.plan(circle(), circle("other", group="else"), policy={"writers": ["ui"]})
        pending = self.apply(p)
        receipt = {"document_id": self.id, "instance": pending["step"]["instance"],
                   "view": "main", "object_ref": "ui-ref", "observations": []}
        with patch("kompas_mcp24.workflow.time.time", return_value=pending["step"]["expires_at"] + 1):
            with self.assertRaises(CadError) as error:
                self.flow.resume(pending["token"], receipt)
        self.assertEqual(error.exception.code, "token_expired")
        fresh = self.flow.inspect(self.id)
        second = self.apply(p, "next", fresh["revision"], "else")
        self.assertEqual(second["status"], "ui_required")

    def test_ui_forbidden_com_never_calls_api_and_unavailable_is_reported(self):
        strict = {"policy": {"writers": ["ui"], "readers": ["ui_properties"]}}
        self.backend.ui_only = True
        strict_doc = self.flow.document("create", str(self.root / "strict.fixture"), metadata=strict)
        self.assertTrue(strict_doc["document_id"])
        class StrictNoUI(FixtureBackend):
            mode = "kompas"
            open_document_ui = None
            snapshot_ui = None
        backend = StrictNoUI()
        backend.ui_only = True
        other = Workflow(self.root / "strict-state", backend)
        with self.assertRaises(CadError) as error:
            other.document("create", str(self.root / "strict-other.fixture"), metadata=strict)
        self.assertEqual(error.exception.code, "ui_unavailable")

    def test_read_phase_rejects_unrelated_or_precommit_panel_evidence(self):
        p = self.plan()
        self.backend.missing = {"radius"}
        result = self.apply(p)
        self.assertEqual(result["step"]["action"], "inspect")
        bad_receipt = {"document_id": self.id, "instance": "test-fixture", "view": "main",
                       "object_ref": "ref-1", "phase": "command_parameters",
                       "observations": [{"property": "radius", "channel": "ui_properties",
                                          "observed": 2, "evidence_ref": "panel-1"}]}
        result = self.flow.resume(result["token"], bad_receipt)
        self.assertNotEqual(result["status"], "verified")
        self.assertEqual(self.backend.create_count, 1)

    def test_checkpoint_copy_manifest_reopen_rebind_and_exclusive_destination(self):
        p = self.plan()
        applied = self.apply(p)
        dest = self.root / "checked.fixture"
        saved = self.flow.checkpoint(self.id, str(dest), applied["revision"])
        manifest = json.loads(Path(saved["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["sha256"], hashlib.sha256(dest.read_bytes()).hexdigest())
        self.assertEqual(manifest["plan_id"], p["plan_id"])
        self.assertTrue(manifest["journal"])
        with self.assertRaises(CadError):
            self.flow.checkpoint(self.id, str(dest), applied["revision"])
        reopened = self.flow.document("open", str(dest))
        self.assertNotEqual(reopened["document_id"], self.id)
        inspection = self.flow.inspect(reopened["document_id"], ["wire"])
        self.assertEqual(inspection["objects"]["wire"]["verification"]["status"], "verified")

    def test_checkpoint_rebind_reports_identical_candidates_without_deleting(self):
        p = self.plan()
        applied = self.apply(p)
        self.backend.docs[self.path]["manual"] = copy.deepcopy(self.object("ref-1"))
        current = self.flow.inspect(self.id)
        dest = self.root / "ambiguous.fixture"
        self.flow.checkpoint(self.id, str(dest), current["revision"])
        reopened = self.flow.document("open", str(dest))
        report = self.flow.inspect(reopened["document_id"], ["wire"])
        self.assertEqual(report["objects"]["wire"]["status"], "ambiguous")
        self.assertEqual(len(self.backend.docs[str(dest)]), 2)

    def test_tightened_document_policy_is_applied_to_older_plan(self):
        p = self.plan()
        self.flow.document("open", self.path, metadata={"ui_only": True})
        self.backend.ui_only = True
        result = self.apply(p)
        self.assertEqual(result["operations"][0]["status"], "blocked_unavailable")
        self.assertFalse(self.backend.docs[self.path])

    def test_duplicate_key_requires_original_expected_revision(self):
        p = self.plan()
        first = self.apply(p)
        with self.assertRaises(CadError) as error:
            self.apply(p, revision=first["revision"])
        self.assertEqual(error.exception.code, "idempotency_conflict")

    def test_meta_policy_invalid_channel_cannot_silently_downgrade(self):
        with self.assertRaises(CadError) as error:
            self.plan(policy={"writers": ["apo", "ui"]})
        self.assertEqual(error.exception.code, "invalid_policy")

    def test_client_ui_unavailable_preserves_proven_absence(self):
        p = self.plan(policy={"writers": ["ui"]})
        pending = self.apply(p)
        receipt = {"document_id": self.id, "view": "main", "instance": "test-fixture",
                   "status": "ui_unavailable", "started": False}
        result = self.flow.resume(pending["token"], receipt)
        self.assertEqual(result["status"], "ui_unavailable")
        self.assertEqual(result["operations"][0]["write_status"], "not_applied")
        self.assertFalse(self.backend.docs[self.path])

    def test_read_step_accepts_only_reselected_precise_fields(self):
        p = self.plan()
        self.backend.missing = {"radius"}
        result = self.apply(p)
        self.assertEqual(result["step"]["action"], "inspect")
        receipt = {"document_id": self.id, "instance": "test-fixture", "view": "main",
                   "object_ref": "ref-1", "phase": "post_selection",
                   "observations": [{"property": "radius", "channel": "ui_properties",
                                     "field": "Радиус", "reselected": True, "precision": 0.001,
                                     "observed": 2, "evidence_ref": "captured-panel"}]}
        result = self.flow.resume(result["token"], receipt)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.backend.create_count, 1)

    def test_duplicate_or_mismatching_object_ref_does_not_authenticate_ui_object(self):
        self.backend.docs[self.path]["manual"] = {
            "view":"main", "properties":{"center":[0,0],"native_type":"circle","radius":2}}
        self.doc = self.flow.document("status", document_id=self.id)
        p = self.plan(policy={"writers":["ui"]})
        issued = self.apply(p)
        result = self.flow.resume(issued["token"], {"document_id":self.id,"instance":"test-fixture",
                                "view":"main","object_ref":"manual","observations":[]})
        self.assertNotEqual(result["status"],"verified")
        self.assertEqual(list(self.backend.docs[self.path]),["manual"])

    def test_feature_mismatch_blocks_dependent_on_other_projection(self):
        other_views = {"main": {"origin": [0, 0], "scale": 1, "angle_deg": 0},
                       "top": {"origin": [0, 20], "scale": 1, "angle_deg": 0}}
        self.backend.open_document_ui = lambda path, create, metadata: {
            "path": path, "mode": "offline", "instance": "test-fixture", "views": other_views}
        self.doc = self.flow.document("open", self.path)
        a, b = circle("front"), {**circle("top"), "view": "top"}
        relation = {"id":"alignment","feature_id":"face","rule":"axial_distance","expected_mm":0,
                    "measurements":[{"target":k,"property":"center","origin":[0,0],"axis":[1,0]}
                                    for k in ("front","top")]}
        payload = {"view":"main","frame":"view_mm","operations":[a,b,circle("derived",depends_on=["top"],group="next")],
                   "relations":[relation]}
        p = self.flow.plan(self.id,payload)
        self.apply(p)
        valid = self.flow.inspect(self.id)
        self.assertEqual(valid["relations"]["alignment"]["status"], "verified")
        self.object("ref-1")["properties"]["center"] = [15,0]
        fresh = self.flow.inspect(self.id)
        self.assertEqual(fresh["relations"]["alignment"]["status"], "stale")
        blocked = self.apply(p,"dependent",fresh["revision"],"next")
        self.assertEqual(blocked["operations"][0]["status"], "blocked_dependency")
        self.assertEqual(self.backend.create_count,2)

    def test_outside_document_view_change_prevents_old_compiled_transform(self):
        plans = self.plan()
        self.backend.snapshot = lambda descriptor: {"complete":True, "warnings":[], "objects":{},
                                                     "views":{"main":{"origin":[4,0],"scale":10,"angle_deg":0}}}
        now = self.flow.inspect(self.id)
        with self.assertRaises(CadError) as error:
            self.apply(plans, revision=now["revision"])
        self.assertEqual(error.exception.code,"stale_plan")
        self.assertEqual(self.backend.create_count,0)

    def test_checkpoint_does_not_publish_after_concurrent_edit(self):
        p = self.plan()
        result = self.apply(p)
        exporter = self.backend.checkpoint
        def move_during_copy(doc, destination):
            exporter(doc, destination)
            self.object("ref-1")["properties"]["center"] = [12,0]
        self.backend.checkpoint = move_during_copy
        dest = self.root / "raced.fixture"
        with self.assertRaises(CadError) as error:
            self.flow.checkpoint(self.id,str(dest),result["revision"])
        self.assertEqual(error.exception.code,"stale_revision")
        self.assertFalse(dest.exists())
        self.assertFalse(Path(str(dest) + ".manifest.json").exists())


    def test_region_preview_marked_with_observed_revision(self):
        result = self.flow.inspect(self.id, region={"view": "main", "bounds": [-1, -1, 2, 2]})
        self.assertEqual(result["preview"]["source"], "simulated")
        self.assertEqual(result["preview"]["revision"], result["revision"])

    def test_inspection_mode_cannot_select_a_writer_even_if_backend_advertises_one(self):
        class ReadOnlyFixture(FixtureBackend):
            mode = "inspect"
        backend = ReadOnlyFixture()
        path = self.root / "readonly.fixture"
        path.write_text('{"manual":{"view":"main","properties":{"native_type":"circle","radius":3}}}')
        reader = Workflow(self.root / "inspection-state",backend)
        for call in (lambda: reader.document("create", str(self.root/"forbidden.fixture")),
                     lambda: reader.apply("x","x","x","x"),
                     lambda: reader.resume("x",{}),
                     lambda: reader.checkpoint("x",str(self.root/"forbidden-copy.fixture"),"x")):
            with self.assertRaises(CadError) as error:
                call()
            self.assertEqual(error.exception.code,"read_only")
        backend.complete = False
        doc = reader.document("open",str(path))
        plan = reader.plan(doc["document_id"], {"view":"main","frame":"view_mm","operations":[circle()]})
        self.assertEqual(plan["operations"][0]["status"],"blocked_unavailable")
        self.assertFalse(doc["policy"]["writers"])
        inspected = reader.inspect(doc["document_id"])
        self.assertFalse(inspected["scope_complete"])
        self.assertEqual(inspected["scope_objects"]["manual"]["properties"]["radius"],3)

    def test_checkpoints_allow_only_flag_clear_from_saving_working_copy(self):
        p = self.plan()
        old_snapshot = self.backend.snapshot
        flag = [True]
        self.backend.snapshot = lambda doc: {**old_snapshot(doc), "modified":flag[0]}
        current = self.flow.document("status",document_id=self.id)
        self.apply(p,revision=current["revision"])
        current = self.flow.inspect(self.id)
        exporter = self.backend.checkpoint
        def save(doc,destination):
            exporter(doc,destination)
            flag[0] = False
        self.backend.checkpoint = save
        result = self.flow.checkpoint(self.id,str(self.root/"saved.fixture"),current["revision"])
        self.assertTrue(Path(result["path"]).is_file())
        self.assertEqual(result["revision"], self.flow.inspect(self.id)["revision"])

    def test_dependency_verified_under_old_plan_cannot_satisfy_changed_plan(self):
        old = self.plan(circle(radius=2))
        good = self.apply(old)
        new = self.plan(circle(radius=10),circle("dependent",depends_on=["wire"],group="second"))
        result = self.apply(new,"new",good["revision"],"second")
        self.assertEqual(result["operations"][0]["status"],"blocked_dependency")
        self.assertEqual(self.backend.create_count,1)

    def test_pending_replay_reads_scope_and_only_requests_receipt_for_already_added_object(self):
        plan = self.plan(policy={"writers":["ui"]})
        pending = self.apply(plan)
        self.backend.docs[self.path]["ui-added"] = {
            "view":"main","properties":{"native_type":"circle","center":[0,0],"radius":2}}
        repeated = self.apply(plan)
        self.assertEqual(repeated["token"],pending["token"])
        self.assertEqual(repeated["step"]["action"],"report")
        self.assertEqual(repeated["step"]["object_ref"],"ui-added")
        result = self.flow.resume(repeated["token"], {"document_id":self.id,"instance":"test-fixture",
                                   "view":"main","object_ref":"ui-added","observations":[]})
        self.assertEqual(result["status"],"verified")
        self.assertEqual(len(self.backend.docs[self.path]),1)

    def test_feature_violation_cannot_be_reported_as_verified_group(self):
        views = {"main":{"origin":[0,0],"scale":1,"angle_deg":0},"top":{"origin":[0,5],"scale":1,"angle_deg":0}}
        self.backend.open_document_ui = lambda path, create, metadata:{
            "path":path,"mode":"offline","instance":"test-fixture","views":views}
        self.doc = self.flow.document("open",self.path)
        payload = {"view":"main","frame":"view_mm","operations":[circle("a"),{**circle("b"),"view":"top"}],
                   "relations":[{"id":"axial","feature_id":"f","rule":"axial_distance","expected_mm":3,
                                 "measurements":[{"target":key,"property":"center","origin":[0,0],"axis":[1,0]}
                                                 for key in ("a","b")]}]}
        plan = self.flow.plan(self.id,payload)
        result = self.apply(plan)
        self.assertEqual(result["relations"]["axial"]["status"],"mismatch")
        self.assertNotEqual(result["status"],"verified")

    def test_stale_binding_never_moves_to_identical_manual_object_after_reopen(self):
        p = self.plan(circle(),circle("next",depends_on=["wire"],group="dependent"))
        self.apply(p)
        old = copy.deepcopy(self.object("ref-1"))
        self.object("ref-1")["properties"]["center"] = [17,0]
        self.backend.docs[self.path]["manual-copy"] = old
        fresh = self.flow.inspect(self.id)
        target = self.root / "foreign-match.fixture"
        self.flow.checkpoint(self.id,str(target),fresh["revision"])
        reopened = self.flow.document("open",str(target))
        binding = self.flow.inspect(reopened["document_id"],["wire"])["objects"]["wire"]
        self.assertIsNone(binding["ref"])
        self.assertNotEqual(binding["status"],"verified")
        group = self.flow.apply(reopened["document_id"],reopened["plan_id"],reopened["revision"],
                                "dependent","dependent")
        self.assertEqual(group["operations"][0]["status"],"blocked_dependency")
        self.assertEqual(len(self.backend.docs[str(target)]),2)

    def test_complete_names_with_missing_neighbour_geometry_block_write(self):
        before = self.backend.snapshot
        self.backend.snapshot = lambda doc: {**before(doc),"scope_complete":False,
                                              "warnings":[{"ref":"manual","property":"geometry"}]}
        current = self.flow.inspect(self.id)
        self.assertFalse(current["scope_complete"])
        self.assertTrue(current["inventory_complete"])
        p = self.plan()
        with self.assertRaises(CadError) as error:
            self.apply(p,revision=current["revision"])
        self.assertEqual(error.exception.code,"scope_unobservable")
        self.assertEqual(self.backend.create_count,0)

    def test_timeout_with_complete_names_and_unread_geometry_stays_unknown(self):
        before = self.backend.snapshot
        self.backend.snapshot = lambda doc: {**before(doc),"scope_complete":self.backend.create_count == 0}
        p = self.plan()
        self.doc = self.flow.inspect(self.id)
        self.backend.next_effect = "fail_absent"
        result = self.apply(p)
        self.assertEqual(result["operations"][0]["write_status"],"unknown")
        self.assertEqual(self.backend.create_count,1)
        with self.assertRaises(CadError):
            self.apply(p)
        self.assertEqual(self.backend.create_count,1)

    def test_checkpoint_inherits_active_ui_policy_before_open_or_read(self):
        self.backend.ui_only = True
        strict = self.flow.document("create",str(self.root/"strict-source.fixture"),metadata={"ui_only":True})
        p = self.flow.plan(strict["document_id"],{"view":"main","frame":"view_mm","operations":[circle()]})
        dest = self.root/"strict-copy.fixture"
        self.flow.checkpoint(strict["document_id"],str(dest),p["revision"])
        reopened = self.flow.document("open",str(dest))
        self.assertNotIn("api",reopened["policy"]["readers"])
        self.assertNotIn("api",reopened["policy"]["writers"])

    def test_unverified_cross_view_relation_invalidates_two_dependency_levels(self):
        views = {"main":{"origin":[0,0],"scale":1,"angle_deg":0},"top":{"origin":[0,8],"scale":1,"angle_deg":0}}
        self.backend.open_document_ui = lambda path,create,metadata:{
            "path":path,"mode":"offline","instance":"test-fixture","views":views}
        self.doc = self.flow.document("open",self.path)
        payload = {"view":"main","frame":"view_mm",
                   "operations":[circle("front"), {**circle("top"),"view":"top"},
                                 circle("x",depends_on=["top"],group="xgroup"),
                                 circle("y",depends_on=["x"],group="ygroup")],
                   "relations":[{"id":"align","feature_id":"face","rule":"axial_distance","expected_mm":0,
                                 "measurements":[{"target":k,"property":"center","origin":[0,0],"axis":[1,0]}
                                                 for k in ("front","top")]}]}
        p = self.flow.plan(self.id,payload)
        pair = self.apply(p)
        self.apply(p,"x",pair["revision"],"xgroup")
        self.object("ref-1")["properties"]["center"] = [26,0]
        fresh = self.flow.inspect(self.id)
        result = self.apply(p,"y",fresh["revision"],"ygroup")
        self.assertEqual(result["operations"][0]["status"],"blocked_dependency")
        self.assertEqual(self.backend.create_count,3)

    def test_unfinished_write_cannot_be_bypassed_by_reopen_alias_or_second_store(self):
        self.backend.workspace = self.root/"isolated"
        path = str(self.backend.workspace/"source.fixture")
        store = self.root/"run-state"
        engine = Workflow(store,self.backend)
        doc = engine.document("create",path)
        plan = engine.plan(doc["document_id"],{"view":"main","frame":"view_mm","operations":[circle()]})
        good = self.backend.snapshot
        missing = [True]
        def interrupted(descriptor):
            if self.backend.create_count and missing[0]:
                raise OSError("post-write observation lost")
            return good(descriptor)
        self.backend.snapshot = interrupted
        unknown = engine.apply(doc["document_id"],plan["plan_id"],doc["revision"],"original")
        self.assertEqual(unknown["operations"][0]["write_status"],"unknown")
        missing[0] = False
        again = Workflow(store,self.backend)
        peer = Workflow(self.root/"other-store",self.backend)
        for call in (lambda:again.document("reopen",document_id=doc["document_id"]),
                     lambda:again.document("open",path),
                     lambda:peer.document("open",path)):
            with self.assertRaises(CadError) as error:
                call()
            self.assertEqual(error.exception.code,"recovery_required")
        recovered = again.inspect(doc["document_id"])
        self.assertEqual(recovered["objects"]["wire"]["status"],"verified")
        reopened = again.document("reopen",document_id=doc["document_id"])
        self.assertEqual(reopened["document_id"],doc["document_id"])
        self.assertEqual(again.apply(doc["document_id"],plan["plan_id"],doc["revision"],"original")["status"],"verified")
        self.assertEqual(self.backend.create_count,1)

    def test_lost_scope_returns_all_dependents_without_attempting_second_write(self):
        before = self.backend.snapshot
        self.backend.snapshot = lambda doc: {**before(doc),"scope_complete":self.backend.create_count == 0}
        p = self.plan(circle(),circle("after",depends_on=["wire"]))
        self.doc = self.flow.inspect(self.id)
        self.backend.next_effect = "fail_absent"
        result = self.apply(p)
        self.assertEqual([(x["write_status"],x["status"]) for x in result["operations"]],
                         [("unknown","unknown"),("not_applied","blocked_dependency")])
        self.assertEqual(self.backend.create_count,1)

    def test_new_store_opening_strict_checkpoint_cannot_read_through_api(self):
        self.backend.workspace = self.root/"shared-files"
        first = Workflow(self.root/"state-1",self.backend)
        entity = self.backend.workspace/"original.fixture"
        doc = first.document("create",str(entity))
        p = first.plan(doc["document_id"],{"view":"main","frame":"view_mm","operations":[circle()]},
                       {"writers":["ui"],"readers":["ui_properties"]})
        saved = self.backend.workspace/"checkout.fixture"
        first.checkpoint(doc["document_id"],str(saved),p["revision"])
        self.backend.ui_only = True
        peer = Workflow(self.root/"state-2",self.backend)
        report = peer.document("open",str(saved))
        self.assertNotIn("api",report["policy"]["readers"])
        self.assertNotIn("api",report["policy"]["writers"])

    def test_distinct_journals_sharing_workspace_respect_outstanding_ui(self):
        self.backend.workspace = self.root / "shared"
        a = Workflow(self.root / "first-state", self.backend)
        b = Workflow(self.root / "second-state", self.backend)
        path = str(self.backend.workspace / "drawing.fixture")
        da = a.document("create", path)
        db = b.document("open", path)
        payload = {"view":"main","frame":"view_mm","operations":[circle()]}
        pa = a.plan(da["document_id"],payload,{"writers":["ui"]})
        pb = b.plan(db["document_id"],payload)
        pending = a.apply(da["document_id"],pa["plan_id"],da["revision"],"a")
        with self.assertRaises(CadError) as error:
            b.apply(db["document_id"],pb["plan_id"],db["revision"],"b")
        self.assertEqual(error.exception.code,"window_busy")
        a.resume(pending["token"],{"document_id":da["document_id"],"instance":"test-fixture",
                                  "view":"main","status":"ui_unavailable","started":False})
        self.assertEqual(b.apply(db["document_id"],pb["plan_id"],db["revision"],"b")["status"],"verified")


if __name__ == "__main__":
    unittest.main()
