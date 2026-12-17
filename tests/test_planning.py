import math
import unittest

from kompas_mcp24.common import CadError
from kompas_mcp24.planning import compile_plan


VIEWS = {
    "wire_sample": {"origin": [10, 20], "scale": 2, "angle_deg": 90},
    "top": {"origin": [0, 0], "scale": 1, "angle_deg": 0},
}
FIELDS = {
    "line": "native_type start end style",
    "circle": "native_type center radius style",
    "arc": "native_type start through end center radius style",
    "spline": "native_type points style",
    "center_mark": "native_type native_center_mark_or_circle_axes axes target center",
    "hatch": "native_type outer islands angle_deg spacing_mm material_probes",
    "position_leader": "native_type tip shelf text target tip_in_target",
    "dimension": "native_type kind start end center target radius orientation position nominal_value",
}


def capabilities():
    return {
        op: {"writers": ["ui", "api"], "readers": {p: ["api", "ui_properties"] for p in fields.split()}}
        for op, fields in FIELDS.items()
    }


def compile_ops(*operations, **extra):
    payload = {"view": "wire_sample", "frame": "view_mm", "operations": list(operations), **extra}
    return compile_plan(payload, {"views": VIEWS}, capabilities())


class PlanningTests(unittest.TestCase):
    def setUp(self):
        self.wire = {"id": "wire", "op": "circle", "center": [0, 0], "radius": 2.25, "style": "Основная"}
        self.axes = {"id": "wire.axes", "op": "center_mark", "target": "wire", "axes": ["horizontal", "vertical"]}
        self.fill = {
            "id": "wire.fill", "op": "hatch", "outer": ["wire"], "islands": [],
            "seed": [0, 0.8], "angle_deg": 45, "spacing_mm": 1.25,
        }

    def test_spec_example_checks_and_implicit_dependencies(self):
        plan = compile_ops(self.fill, self.axes, self.wire, checks=[
            {"target": "wire", "properties": ["native_type", "center", "radius", "style"]},
            {"target": "wire.axes", "properties": ["native_center_mark_or_circle_axes", "center", "axes"]},
            {"target": "wire.fill", "properties": ["native_type", "outer", "islands", "angle_deg", "spacing_mm"]},
        ])
        self.assertEqual(plan["status"], "ready")
        self.assertEqual(plan["operations"][0]["id"], "wire")
        ops = {op["id"]: op for op in plan["operations"]}
        self.assertEqual(ops["wire.fill"]["depends_on"], ["wire"])
        self.assertEqual(ops["wire.axes"]["expected"]["center"], [0, 0])
        self.assertIs(ops["wire.axes"]["expected"]["native_center_mark_or_circle_axes"], True)
        self.assertNotIn("seed", ops["wire.fill"]["required"])
        self.assertEqual(ops["wire"]["writer"], "api")
        self.assertEqual(plan["schema_version"], 1)

    def test_sheet_frame_transforms_lengths_points_and_angles(self):
        wire = dict(self.wire, center=[8, 24], radius=4)
        fill = dict(self.fill, seed=[8, 24], angle_deg=120, spacing_mm=2)
        plan = compile_ops(wire, fill, frame="sheet_mm")
        a, b = plan["operations"]
        self.assertAlmostEqual(a["params"]["center"][0], 2)
        self.assertAlmostEqual(a["params"]["center"][1], 1)
        self.assertEqual(a["params"]["radius"], 2)
        self.assertEqual(b["params"]["spacing_mm"], 1)
        self.assertAlmostEqual(b["params"]["angle_deg"], 30)
        self.assertEqual(b["frame"], "view_mm")

    def test_line_alias_and_major_arc(self):
        line = {"id": "a", "op": "line", "x1": 0, "y1": 0, "x2": 1, "y2": 0}
        arc = {"id": "b", "op": "arc", "start": [1, 0], "through": [-1, 0], "end": [0, 1]}
        a, b = compile_ops(line, arc)["operations"]
        self.assertEqual(a["params"], {"start": [0, 0], "end": [1, 0]})
        self.assertEqual(b["params"]["center"], [0, 0])
        self.assertEqual(b["params"]["radius"], 1)
        self.assertFalse(b["params"]["ccw"])
        self.assertIn("through", b["required"])

    def test_does_not_silently_ignore_unknown_parameters_or_ambiguous_geometry(self):
        examples = [
            dict(self.wire, colour="blue"), dict(self.wire, radius=math.inf),
            dict(self.wire, radius=True), dict(self.wire, radius=0), dict(self.wire, style=2),
            {"id": "b", "op": "line", "start": [1, 2], "end": [1, 2]},
            {"id": "b", "op": "line", "start": [1, 2], "end": [1, 3], "x1": 0},
            {"id": "b", "op": "arc", "start": [1, 0], "through": [0, 0], "end": [-2, 0]},
            {"id": "b", "op": "spline", "points": [[0, 0], [0, 0], [1, 2]]},
            {"id": "b", "op": "polyline", "points": [[0, 0], [1, 0]]},
        ]
        for op in examples:
            with self.subTest(op=op), self.assertRaises(CadError):
                compile_ops(op)

    def test_unknown_dangling_cyclic_or_wrong_view_references_rejected(self):
        for ops in [
            [self.wire, self.wire], [dict(self.wire, depends_on=["missing"])],
            [dict(self.wire, depends_on=["wire.axes"]), self.axes],
            [self.wire, dict(self.axes, view="top")],
            [dict(self.wire, view="nowhere")], [dict(self.wire, frame="unmarked")],
            [dict(self.wire, op="line", start=[0, 0], end=[1, 0]), self.axes],
        ]:
            with self.subTest(ops=ops), self.assertRaises(CadError):
                compile_ops(*ops)
        with self.assertRaises(CadError):
            compile_ops(self.wire, schema_version=25)
        with self.assertRaises(CadError):
            compile_ops(self.wire, units="inch")

    def test_route_intersection_and_independent_group(self):
        caps = capabilities()
        caps["circle"]["readers"]["native_type"] = ["image"]
        arc = {"id": "arc", "op": "arc", "start": [0, 0], "through": [1, 1], "end": [2, 0]}
        payload = {"view": "wire_sample", "frame": "view_mm", "operations": [self.wire, self.fill, arc]}
        plan = compile_plan(payload, {"views": VIEWS}, caps, {"writers": ["ui"], "readers": ["api", "image"]})
        by_id = {op["id"]: op for op in plan["operations"]}
        self.assertEqual(plan["status"], "blocked_unverifiable")
        self.assertIsNone(by_id["wire"]["writer"])
        self.assertEqual(by_id["wire.fill"]["status"], "blocked_dependency")
        self.assertEqual(by_id["arc"]["writer"], "ui")
        self.assertEqual(by_id["arc"]["readers"]["through"], ["api"])
        self.assertTrue(any(i.get("property") == "native_type" for i in plan["issues"]))

    def test_checked_properties_cannot_drop_mandatory_fields_or_invent_expectations(self):
        o = compile_ops(self.wire, checks=[{"target": "wire", "properties": ["radius"]}])["operations"][0]
        self.assertIn("native_type", o["required"])
        with self.assertRaises(CadError):
            compile_ops(self.wire, checks=[{"target": "wire", "properties": ["secret"]}])
        with self.assertRaises(CadError):
            compile_ops(dict(self.wire, tolerances={"radius": -1}))

    def test_dimensions_groups_and_spline(self):
        linear = {"id": "l", "op": "dimension", "kind": "linear", "orientation": "horizontal",
                  "start": [0, 0], "end": [3, 4], "position": [0, 7]}
        dia = {"id": "d", "op": "dimension", "kind": "diameter", "target": "wire", "position": [4, 5]}
        spline = {"id": "s", "op": "spline", "points": [[0, 0], [1, 2], [2, 1]], "style": "Для линии обрыва"}
        leader = {"id": "pos", "op": "position_leader", "tip": [0, 1], "shelf": [6, 4], "text": "7"}
        pp = compile_ops(self.wire, groups=[{"id": "details", "operations": [dia, linear, spline, leader]}])
        by_id = {o["id"]: o for o in pp["operations"]}
        self.assertEqual(by_id["l"]["expected"]["nominal_value"], 3)
        self.assertAlmostEqual(by_id["d"]["expected"]["nominal_value"], 4.50)
        self.assertEqual(by_id["d"]["params"]["kind"], "diametral")
        self.assertEqual(by_id["s"]["group"], "details")
        self.assertEqual(by_id["pos"]["expected"]["text"], "7")

    def test_hatch_uses_complete_closed_loops_and_tests_seed(self):
        hole = dict(self.wire, id="bore", radius=0.5)
        fill = dict(self.fill, islands=["bore"], probes=[
            {"id": "bore.empty", "point": [0, 0], "filled": False}])
        o = compile_ops(self.wire, hole, fill)["operations"][-1]
        self.assertEqual(o["params"]["islands"], [["bore"]])
        self.assertIn("material_probes", o["required"])
        for invalid in [dict(fill, seed=[0.1, 0]), dict(fill, islands=["wire"]),
                        dict(fill, probes=[{"id": "bore", "point": [0.5, 0], "filled": True}])]:
            with self.subTest(invalid=invalid), self.assertRaises(CadError):
                compile_ops(self.wire, hole, invalid)
        line = {"id":"edge","op":"line","start":[1,0],"end":[2,0]}
        with self.assertRaises(CadError):
            compile_ops(line, dict(self.fill, outer=["edge"]))

    def test_projection_relation_validates_members(self):
        other = dict(self.wire, id="other", view="top")
        r = {"id": "face-distance", "feature_id": "cylinder.face", "rule": "axial_distance",
             "measurements": [{"target": t, "property": "center", "origin": [0, 0], "axis": [2, 0]}
                              for t in ["wire", "other"]], "expected_mm": 124, "tolerance_mm": 0.05}
        p = compile_ops(self.wire, other, relations=[r])
        self.assertEqual(p["relations"][0]["measurements"][1]["axis"], [1, 0])
        with self.assertRaises(CadError):
            compile_ops(self.wire, relations=[r])

    def test_declared_capability_variants_and_style_availability(self):
        caps = capabilities()
        caps["dimension"]["variants"] = {"diametral":{"writers":["ui"],"readers":{"position":[]}}}
        caps["circle"]["api_styles"] = ["Основная"]
        payload = {"view":"top","frame":"view_mm","operations":[dict(self.wire,style="Из документа"),
                   {"id":"d","op":"dimension","kind":"diameter","target":"wire","position":[2,2]}]}
        ops = compile_plan(payload,{"views":VIEWS},caps)["operations"]
        self.assertEqual(ops[0]["writer"], "ui")
        self.assertEqual(ops[1]["readers"]["position"], [])
        self.assertEqual(ops[1]["status"], "blocked_unverifiable")

    def test_probe_curve_limit_stops_plan_before_an_unreadable_spline_hatch(self):
        caps = capabilities()
        caps["hatch"]["probe_curve_types"] = ["line","circle"]
        edge = {"id":"curve","op":"spline","points":[[0,0],[3,0],[1,2],[0,0]]}
        fill = dict(self.fill,outer=["curve"],seed=[1,0.5],probes=[{"id":"metal","point":[1,1],"filled":True}])
        p = compile_plan({"view":"top","frame":"view_mm","operations":[edge,fill]}, {"views":VIEWS}, caps)
        self.assertEqual(p["status"], "blocked_unverifiable")
        self.assertEqual(p["operations"][1]["readers"]["material_probes"], [])

    def test_normalizes_explicit_sheet_tolerance_alongside_measurement(self):
        p = compile_ops(dict(self.wire,center=[10,22],radius=4, tolerances={"center":0.1,"radius":0.04}),
                        frame="sheet_mm")
        op = p["operations"][0]
        self.assertEqual(op["params"]["center"], [1,0])
        self.assertEqual(op["tolerances"]["center"], 0.05)
        self.assertEqual(op["tolerances"]["radius"], 0.02)

    def test_missing_coordinate_frame_requires_binding(self):
        fragment = {"view":"top","operations":[self.wire]}
        with self.assertRaises(CadError):
            compile_plan(fragment,{"views":VIEWS},capabilities())
        p = compile_plan(fragment,{"views":VIEWS,"frame":"view_mm"},capabilities())
        self.assertEqual(p["status"],"ready")
