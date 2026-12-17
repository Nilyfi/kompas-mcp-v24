"""Multiple named drawing regions on one physical view. No physical CAD calls."""

import copy
import json
import math
import tempfile
import unittest
from pathlib import Path

from kompas_mcp24.capabilities import simulated_capabilities
from kompas_mcp24.common import CadError
from kompas_mcp24.evidence import evaluate_relation
from kompas_mcp24.planning import compile_plan


NATIVE = {
    "model": {"origin": [100, 50], "scale": 2, "angle_deg": 90, "native_view": 0},
    "paper": {"origin": [0, 0], "scale": 1, "angle_deg": 0, "native_view": 2},
}
ALIASES = {
    "front": {"native_view": 0, "origin": [120, 70], "scale": 4, "angle_deg": 180},
    "top": {"native_view": "model", "origin": [100, 90], "scale": 1, "angle_deg": 0},
}


def plan(ops, *, aliases=ALIASES, native=NATIVE, **fields):
    payload = {"view": "front", "frame": "view_mm", "operations": ops, **fields}
    return compile_plan(payload, {"views": native, "logical_views": aliases}, simulated_capabilities())


def circle(id, center, radius=1, **fields):
    return {"id": id, "op": "circle", "center": center, "radius": radius, **fields}


class LogicalViewTests(unittest.TestCase):
    def test_two_physical_sheets_and_two_regions_on_one_view(self):
        ops = [
            circle("wire", [1, 2], tolerances={"center": 0.01}),
            {"id": "arc", "op": "arc", "start": [1, 0], "through": [0, 1], "end": [-1, 0]},
            {"id": "axes", "op": "center_mark", "target": "wire", "axes": ["horizontal"]},
            {"id": "fill", "op": "hatch", "outer": ["wire"], "islands": [],
             "seed": [1, 2], "angle_deg": 30, "spacing_mm": 0.5,
             "probes": [{"id": "metal", "point": [1, 2], "filled": True}]},
            circle("top-part", [0, 0], 3, view="top"),
            {"id": "label", "op": "position_leader", "view": "top", "target": "top-part",
             "tip": [0, 0], "shelf": [2, 4], "text": "7"},
            circle("ordinary", [1, 2], view="paper"),
        ]
        result = plan(ops, region={"view":"front","bounds":[0,0,3,4]})
        self.assertEqual(result["status"], "ready")
        by_id = {op["id"]:op for op in result["operations"]}
        wire = by_id["wire"]
        self.assertEqual((wire["view"],wire["logical_view"],wire["source_frame"]), ("model","front","view_mm"))
        self.assertEqual(wire["expected"]["center"], [6,-8])
        self.assertEqual(wire["params"]["radius"], 2)
        self.assertEqual(wire["tolerances"]["center"], 0.02)
        arc = by_id["arc"]
        for prop, value in {"center":[10,-10],"start":[10,-8],"through":[8,-10],
                            "end":[10,-12],"radius":2}.items():
            self.assertEqual(arc["expected"][prop],value)
        self.assertEqual(by_id["axes"]["params"]["axes"], ["vertical"])
        fill = by_id["fill"]
        self.assertEqual(fill["params"]["seed"],[6,-8])
        self.assertEqual(fill["expected"]["angle_deg"],120)
        self.assertEqual(fill["expected"]["spacing_mm"],1)
        self.assertEqual(fill["expected"]["material_probes"][0]["point"],[6,-8])
        self.assertEqual(by_id["top-part"]["params"]["center"], [20,0])
        self.assertEqual(by_id["top-part"]["params"]["radius"], 1.5)
        self.assertEqual(by_id["label"]["params"]["shelf"], [22,-1])
        self.assertEqual(by_id["ordinary"]["params"]["center"], [1,2])
        self.assertEqual(result["region"]["view"],"model")
        self.assertEqual(result["region"]["bounds"],[2,-10,10,-4])
        self.assertEqual(result["logical_views"]["front"]["native_view"],"model")

    def test_input_already_on_sheet_is_transformed_only_once(self):
        result = plan([circle("wire",[116,62],4,frame="sheet_mm",tolerances={"radius":0.1})])
        wire = result["operations"][0]
        self.assertEqual(wire["expected"]["center"],[6,-8])
        self.assertEqual(wire["expected"]["radius"],2)
        self.assertEqual(wire["tolerances"]["radius"],0.05)
        self.assertEqual(wire["source_frame"],"sheet_mm")

    def test_scaled_linear_and_radial_dimensions(self):
        ops = [
            circle("part",[0,0]),
            {"id":"w","op":"dimension","kind":"linear","orientation":"horizontal",
             "start":[0,0],"end":[3,4],"position":[1,6]},
            {"id":"r","op":"dimension","kind":"diameter","target":"part","position":[2,0]},
            {"id":"s","op":"spline","points":[[0,0],[3,0],[2,2]]},
        ]
        _, width, diameter, spline = plan(ops)["operations"]
        self.assertEqual(width["expected"]["orientation"],"vertical")
        self.assertEqual(width["expected"]["nominal_value"],6)
        self.assertEqual(diameter["expected"]["nominal_value"],4)
        self.assertEqual(spline["params"]["points"],[[10,-10],[10,-4],[6,-6]])
        slanted = {"front": dict(ALIASES["front"], angle_deg=135)}
        with self.assertRaises(CadError) as ctx:
            plan(ops, aliases=slanted)
        self.assertEqual(ctx.exception.code,"unsupported_orientation")

    def test_cross_region_distances_are_compared_in_original_model_millimetres(self):
        measurements = [
            {"target":"face-a","property":"center","origin":[0,0],"axis":[1,0]},
            {"target":"face-b","property":"center","origin":[0,0],"axis":[0,1]},
        ]
        relation = {"id":"face","feature_id":"face","rule":"axial_distance","measurements":measurements,
                    "expected_mm":3,"tolerance_mm":0.01}
        result = plan([circle("face-a",[3,1]),circle("face-b",[0,3],view="top")],relations=[relation])
        compiled = result["relations"][0]
        facts = {"face-a":{"properties":{"center":[8,-4]}}, "face-b":{"properties":{"center":[21.5,0]}}}
        self.assertEqual(evaluate_relation(compiled,facts)["status"], "verified")
        second = compiled["measurements"][1]
        self.assertEqual(second["origin"], [20,0])
        self.assertEqual(second["axis"], [1,0])
        self.assertEqual(second["mm_per_native_unit"], 2)
        facts["face-b"]["properties"]["center"] = [22,0]
        self.assertEqual(evaluate_relation(compiled,facts)["status"], "mismatch")

    def test_alias_selectors_do_not_guess_at_an_ambiguous_view_or_cross_region_reference(self):
        duplicates = {**NATIVE, "second": dict(NATIVE["model"])}
        for alias, native in [
            ({"front":dict(ALIASES["front"],native_view=17)},NATIVE),
            ({"front":dict(ALIASES["front"],native_view=False)},NATIVE),
            ({"model":dict(ALIASES["front"])},NATIVE),
            (ALIASES,duplicates),
            ({"front":dict(ALIASES["front"],scale=-1)},NATIVE),
        ]:
            with self.subTest(alias=alias), self.assertRaises(CadError):
                plan([circle("part",[0,0])], aliases=alias,native=native)
        with self.assertRaises(CadError) as ctx:
            plan([circle("part",[0,0]),{"id":"mark","op":"center_mark","view":"top","target":"part","axes":["horizontal"]}])
        self.assertEqual(ctx.exception.code,"cross_view_reference")
        with self.assertRaises(CadError):
            plan([circle("part",[0,0])],logical_views={"front":dict(ALIASES["front"],origin=[0,0])})

    def test_legacy_bindings_point_at_real_view_only_after_alias_projection(self):
        raw = {"main":{"circles":[{"id":"wire","center":[1,2],"radius":1}]},
               "views":{"A":{"paths":[{"id":"seg","points":[[0,0],[2,4]]}]}},
               "bindings":{"main":{"view":"front","frame":"view_mm"}, "A":{"view":"top","frame":"view_mm"}},
               "logical_views":ALIASES}
        original = copy.deepcopy(raw)
        result = compile_plan(raw,{"views":NATIVE},simulated_capabilities())
        wire, line = result["operations"]
        self.assertEqual(wire["params"]["center"],[6,-8])
        self.assertEqual(line["params"]["end"],[22,-1])
        self.assertEqual(line["provenance"]["section"],"A")
        self.assertEqual(raw,original)

    def test_arbitrary_rotation_and_region_boundaries_are_explicit(self):
        aliases = {"small":{"native_view":"paper","origin":[4,6],"scale":1,"angle_deg":45}}
        result = plan([circle("c",[1,0],view="small")],aliases=aliases,
                      region={"view":"small","bounds":[-1,-1,1,1]})
        center = result["operations"][0]["expected"]["center"]
        self.assertAlmostEqual(center[0],4+math.sqrt(0.5))
        self.assertAlmostEqual(center[1],6+math.sqrt(0.5))
        region = result["region"]
        self.assertFalse(region["exact"])
        self.assertEqual(len(region["corners"]),4)
        for actual, expected in zip(region["bounds"], [4-math.sqrt(2),6-math.sqrt(2),4+math.sqrt(2),6+math.sqrt(2)]):
            self.assertAlmostEqual(actual,expected)

    def test_workflow_reads_two_regions_and_retains_foreign_geometry_as_physical_only(self):
        from kompas_mcp24.simulator import SimulatorBackend
        from kompas_mcp24.workflow import Workflow

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            flow = Workflow(root / "state", SimulatorBackend(root / "drawings"))
            doc = flow.document("create", "regions.cad24.json", metadata={"views":NATIVE})
            path = Path(doc["path"])
            data = json.loads(path.read_text(encoding="utf-8"))
            data["entities"]["manual"] = {"kind":"circle","view":"model",
                                          "geometry":{"center":[6,-8],"radius":0.3,"style":"Тонкая"}}
            path.write_text(json.dumps(data), encoding="utf-8")
            flow.document("status", document_id=doc["document_id"])
            payload = {"view":"front", "frame":"view_mm", "logical_views":ALIASES, "operations":[
                circle("wire",[1,2]), circle("top-part",[0,0],3,view="top"),
                {"id":"arc","op":"arc","start":[1,0],"through":[0,1],"end":[-1,0]},
                {"id":"hatch","op":"hatch","outer":["wire"],"islands":[],"seed":[1,2],
                 "angle_deg":30,"spacing_mm":0.5},
                {"id":"label","op":"position_leader","view":"top","tip":[0,0],"shelf":[2,4],"text":"7"},
            ], "region":{"view":"front","bounds":[0,0,3,4]}}
            compiled = flow.plan(doc["document_id"],payload,{"readers":["api"]})
            applied = flow.apply(doc["document_id"],compiled["plan_id"],compiled["revision"],"two-regions")
            self.assertEqual(applied["status"],"verified",applied)
            scope = flow.inspect(doc["document_id"],region=compiled["region"])
            self.assertIn("wire",scope["objects"])
            self.assertNotIn("top-part",scope["objects"])
            self.assertIn("manual",scope["scope_objects"])
            self.assertNotIn("manual",scope["objects"])
            self.assertTrue(all(o["view"] == "model" for o in scope["scope_objects"].values()))
