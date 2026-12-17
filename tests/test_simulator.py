import json
import tempfile
import unittest
from pathlib import Path

from kompas_mcp24.common import CadError, digest
from kompas_mcp24.planning import compile_plan
from kompas_mcp24.simulator import SimulatorBackend


class SimulatorTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name) / "drawings"
        self.backend = SimulatorBackend(self.root)

    def test_offline_does_not_accept_cad_documents_or_parent_paths(self):
        for name in ("live.cdw", "../outside.cad24.json"):
            with self.subTest(name=name), self.assertRaises(CadError):
                self.backend.open_document(name, True, {})
        self.assertFalse((self.root.parent / "outside.cad24.json").exists())

    def test_observations_come_from_stored_geometry_and_arc_branch(self):
        doc = self.backend.open_document("example.cad24.json", True, {})
        p = {"start": [1,0], "through": [0,-1], "end": [-1,0],
             "center": [0,0], "radius": 1, "ccw": False}
        ref = self.backend.create(doc, {"op":"arc","view":"main","params":p,
                                  "expected":{"radius":500}}, {})
        props = self.backend.snapshot(doc)["objects"][ref]["properties"]
        self.assertEqual(props["radius"], 1)
        self.assertIs(props["through"]["ccw"], False)
        self.assertEqual(props["native_type"], "arc")
        self.assertEqual(self.backend.snapshot(doc)["source"], "simulation")

    def test_fake_checkpoint_is_exclusive_and_reopenable(self):
        doc = self.backend.open_document("a.cad24.json", True, {})
        self.backend.checkpoint(doc, str(self.root / "saved.cad24.json"))
        saved = self.backend.open_document("saved.cad24.json", False, {})
        self.assertEqual(self.backend.snapshot(doc)["objects"], self.backend.snapshot(saved)["objects"])
        with self.assertRaises(CadError):
            self.backend.checkpoint(doc, str(self.root / "saved.cad24.json"))

    def test_descriptor_and_observation_report_the_single_simulated_sheet(self):
        sheets = [{"number": 1, "name": "Лист 1"}]
        doc = self.backend.open_document("sheet.cad24.json", True, {"sheets": sheets})
        self.assertEqual(doc.get("sheets"), sheets)
        self.assertEqual(self.backend.snapshot(doc).get("sheets"), sheets)

    def test_unsupported_sheet_metadata_fails_before_drawing_creation(self):
        for i, sheets in enumerate(([], [{"number": 2, "name": "Лист 2"}], [{"number": True, "name": "Лист 1"}])):
            with self.subTest(sheets=sheets):
                name = f"unsupported-{i}.cad24.json"
                with self.assertRaises(CadError) as caught:
                    self.backend.open_document(name, True, {"sheets": sheets})
                self.assertEqual(caught.exception.code, "invalid_sheet")
                self.assertFalse((self.root / name).exists())

    def test_digest_is_deterministic_and_rejects_nonfinite(self):
        self.assertEqual(digest({"a":1,"b":2}), digest({"b":2,"a":1}))
        with self.assertRaises(ValueError):
            digest(float("nan"))

    def test_normalized_hatch_checks_seed_against_measured_island_and_unknown_curves(self):
        doc = self.backend.open_document("material.cad24.json", True, {})
        path = Path(doc["path"])
        planned = compile_plan({"view": "main", "frame": "view_mm", "operations": [
            {"id": "body", "op": "circle", "center": [0, 0], "radius": 5},
            {"id": "hole", "op": "circle", "center": [3, 0], "radius": 1},
            {"id": "fill", "op": "hatch", "outer": ["body"], "islands": [["hole"]], "seed": [0, 0],
             "angle_deg": 45, "spacing_mm": 1},
        ]}, doc, self.backend.capabilities())["operations"]
        body, hole, hatch = planned
        bindings = {op["id"]: self.backend.create(doc, op, {}) for op in (body, hole)}
        data = json.loads(path.read_bytes())
        # The saved bore was moved onto a seed which was valid in the plan.
        bore = data["entities"][bindings["hole"]]
        bore["geometry"]["center"] = [0, 0]
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaises(CadError) as rejected:
            self.backend.create(doc, hatch, bindings)
        self.assertEqual(rejected.exception.code, "invalid_hatch_seed")
        self.assertEqual(path.read_bytes(), before)

        # A closed spline substituted for an observed circle cannot establish
        # material containment from its end points.
        bore.update(kind="spline", geometry={"points": [[2, 0], [3, 1], [3, -1], [2, 0]]})
        path.write_text(json.dumps(data), encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaises(CadError) as unknown:
            self.backend.create(doc, hatch, bindings)
        self.assertEqual(unknown.exception.code, "unverifiable_seed")
        self.assertEqual(path.read_bytes(), before)
