import unittest

from kompas_mcp24.evidence import evaluate, evaluate_relation
from kompas_mcp24.geometry import material_at


def observed(prop, value, channel="api", **metadata):
    return {"property": prop, "observed": value, "channel": channel,
            "evidence_ref": "fixture:" + channel, **metadata}


class EvidenceTests(unittest.TestCase):
    def test_gaps_and_wrong_native_type(self):
        expectation = {"native_type": "hatch", "angle_deg": 45}
        rows = [observed("native_type", "hatch", "image"), observed("angle_deg", 45)]
        report = evaluate(expectation, list(expectation), rows)
        self.assertEqual(report["status"], "partial")
        self.assertEqual(report["properties"]["native_type"]["status"], "partial")
        rows.append(observed("native_type", "line"))
        self.assertEqual(evaluate(expectation, list(expectation), rows)["status"], "mismatch")
        self.assertEqual(evaluate(expectation, list(expectation),
                                  [observed("native_type", "hatch"), observed("angle_deg", 225)])["status"], "verified")

    def test_rounding_conflict_and_origin_are_preserved(self):
        exact = observed("radius", 2.04)
        panel = observed("radius", 2.0, "ui_properties", reselected=True, field="Radius", precision=0.1)
        args = ({"radius": 2.04}, ["radius"])
        self.assertEqual(evaluate(*args, [panel], {"radius": 0.005})["status"], "partial")
        self.assertEqual(evaluate(*args, [panel, exact], {"radius": 0.005})["status"], "verified")
        panel["observed"] = 3.0
        report = evaluate(*args, [exact, panel], {"radius": 0.005})
        self.assertEqual(report["status"], "conflict")
        self.assertEqual([r["observed"] for r in report["properties"]["radius"]["observations"]], [2.04, 3.0])
        self.assertEqual(evaluate(*args, [dict(exact, evidence_ref="")])["status"], "partial")
        self.assertEqual(evaluate(*args, [dict(panel, reselected=False)])["status"], "partial")

    def test_conflict_does_not_count_duplicate_api_calls_as_two_readers(self):
        sample = observed("style", "Основная")
        result = evaluate({"style": "Основная"}, ["style"], [sample, dict(sample)])
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["properties"]["style"]["channels"], ["api"])

    def test_arc_membership_in_measured_sweep_and_radius(self):
        upper = {"center": [0, 0], "radius": 1, "start": [1, 0], "end": [-1, 0], "ccw": True}
        expect = {"through": [0, 1]}
        def read(data):
            return evaluate(expect, ["through"], [observed("through", data)])["status"]
        self.assertEqual(read(upper), "verified")
        self.assertEqual(read(dict(upper, ccw=False)), "mismatch")
        self.assertEqual(read(dict(upper, radius=2)), "partial")
        self.assertEqual(read([0, 1]), "partial")
        self.assertEqual(evaluate({"through": [0, 0.5]}, ["through"], [observed("through", upper)])["status"], "mismatch")

    def test_cross_channel_conflict_even_if_another_property_is_missing(self):
        rows = [observed("style", "Основная"),
                observed("style", "Тонкая", "ui_properties", reselected=True, field="style")]
        report = evaluate({"style": "Основная", "center": [1, 1]}, ["style", "center"], rows)
        self.assertEqual(report["status"], "conflict")
        self.assertEqual(report["properties"]["center"]["status"], "partial")

    def test_semantic_loops_preserve_island_topology_and_point_distances(self):
        e = {"outer": ["a", "b", "c", "d"], "islands": [["x", "y"], ["z"]], "center": [0, 0]}
        rows = [observed("outer", ["d", "c", "b", "a"]), observed("islands", [["z"], ["y", "x"]]),
                observed("center", [0.0008, 0.0008])]
        self.assertEqual(evaluate(e, list(e), rows, {"center": 0.001})["status"], "mismatch")
        rows[-1]["observed"] = [0, 0]
        self.assertEqual(evaluate(e, list(e), rows)["status"], "verified")
        rows[1]["observed"] = [["z", "x"], ["y"]]
        self.assertEqual(evaluate(e, list(e), rows)["status"], "mismatch")
        rows[0]["observed"] = ["a", "c", "b", "d"]
        self.assertEqual(evaluate(e, ["outer"], rows)["status"], "mismatch")

    def test_geometry_with_holes_nested_island_and_unknown_boundary(self):
        circles = [[{"native_type":"circle", "center":[0,0], "radius":r}] for r in (10, 3, 1)]
        self.assertIs(material_at([0, 5], circles[0], circles[1:]), True)
        self.assertIs(material_at([0, 2], circles[0], circles[1:]), False)
        self.assertIs(material_at([0, 0], circles[0], circles[1:]), True)
        self.assertIsNone(material_at([3, 0], circles[0], circles[1:]))
        self.assertIsNone(material_at([0, 0], circles[0], [[{"native_type": "spline"}]]))
        square = [{"native_type":"line","start":a,"end":b} for a, b in [
            ([0,0],[2,0]), ([2,2],[2,0]), ([2,2],[0,2]), ([0,2],[0,0])]]
        self.assertIs(material_at([1,1], square, []), True)
        self.assertIs(material_at([3,1], square, []), False)
        self.assertIsNone(material_at([0,1], square, []))
        self.assertIsNone(material_at([1,1], square[:-1], []))

    def test_projection_needs_two_independent_measured_points(self):
        r = {"id":"f", "rule":"axial_distance", "expected_mm":124, "tolerance_mm":0.01,
             "measurements":[{"target":"front","property":"start","origin":[10,0],"axis":[1,0]},
                             {"target":"top","property":"end","origin":[0,20],"axis":[0,-1]}]}
        actual = {"front":{"properties":{"start":[134,2]}}, "top":{"properties":{"end":[4,-104]}}}
        self.assertEqual(evaluate_relation(r, actual)["status"], "verified")
        actual["top"]["properties"]["end"] = [4,-103.8]
        self.assertEqual(evaluate_relation(r, actual)["status"], "mismatch")
        del actual["top"]
        self.assertEqual(evaluate_relation(r, actual)["status"], "partial")

    def test_partially_read_hatch_probes_report_each_missing_location(self):
        expected = [{"id":"metal","point":[0,0],"filled":True},
                    {"id":"groove","point":[1,0],"filled":False}]
        partial = [expected[0], {"id":"groove","point":[1,0],"filled":None}]
        def measure(actual):
            return evaluate({"material_probes":expected}, ["material_probes"], [observed("material_probes",actual)])
        result = measure(partial)
        self.assertEqual(result["status"], "partial")
        samples = result["properties"]["material_probes"]["samples"]
        self.assertEqual(samples["metal"]["status"], "verified")
        self.assertEqual(samples["groove"]["status"], "partial")
        self.assertEqual(measure([expected[0]])["status"], "partial")
        self.assertEqual(measure([dict(expected[0], filled=False)])["status"], "mismatch")

    def test_precommit_values_and_partial_readback_never_become_measurements(self):
        for row in [observed("radius",2,complete=False),
                    observed("radius",2,phase="command_input"), observed("radius", "2.0")]:
            with self.subTest(row=row):
                self.assertEqual(evaluate({"radius":2},["radius"],[row])["status"],"partial")
        self.assertEqual(evaluate({"radius":2},["radius"],[observed("radius",2.01)],{"radius":0.01})["status"],
                         "verified")

    def test_degenerate_polygon_is_unknown(self):
        edges = [{"native_type":"line","start":a,"end":b} for a,b in
                 [([0,0],[2,0]),([2,0],[1,0]),([1,0],[0,0])]]
        self.assertIsNone(material_at([0,1],edges,[]))

    def test_same_artifact_cannot_count_as_a_second_independent_channel(self):
        one = observed("style","Основная")
        clone = dict(one,channel="ui_properties",reselected=True,field="style")
        result = evaluate({"style":"Основная"},["style"],[one,clone])
        self.assertEqual(result["properties"]["style"]["channels"], ["api"])
        clone["observed"] = "Тонкая"
        result = evaluate({"style":"Основная"},["style"],[one,clone])
        self.assertEqual(result["status"],"conflict")
        self.assertEqual(len(result["properties"]["style"]["observations"]),2)

    def test_mixed_revisions_cannot_jointly_verify_an_object(self):
        facts = [observed("native_type","circle",revision="old"),observed("radius",2,revision="new")]
        r = evaluate({"native_type":"circle","radius":2},["native_type","radius"],facts)
        self.assertEqual(r["status"], "conflict")
