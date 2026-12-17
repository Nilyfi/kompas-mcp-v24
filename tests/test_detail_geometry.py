import unittest
from types import SimpleNamespace

from kompas_mcp24 import detail_geometry as detail
from kompas_mcp24.common import CadError
from kompas_mcp24.logical_views import Projection


VIEW = {"origin": [0, 0], "scale": 1, "angle_deg": 0}
IDENTITY = Projection(VIEW, VIEW)


class TestDetailGeometry(unittest.TestCase):
    def test_projects_contour_and_compares_arc_by_geometry(self):
        source = {"origin": [100, 50], "scale": 2, "angle_deg": 90}
        params = {"closed": True, "style": "Тонкая", "segments": [
            {"kind": "line", "start": [0, 0], "end": [10, 0]},
            {"kind": "arc", "start": [10, 0], "through": [5, 5], "end": [0, 0]},
        ]}
        normalized, expected = detail.normalize("contour", params, Projection(source, VIEW))
        self.assertEqual(normalized["segments"][1]["through"], [90, 60])
        self.assertEqual(expected["segments"][1], {
            "kind": "arc", "start": [100, 70], "end": [100, 50],
            "center": [100, 60], "radius": 10, "ccw": True,
        })

    def test_rejects_disconnected_segments(self):
        segments = [{"kind": "line", "start": [0, 0], "end": [1, 0]},
                    {"kind": "line", "start": [2, 0], "end": [3, 0]}]
        with self.assertRaises(CadError):
            detail.normalize("contour", {"segments": segments}, IDENTITY)

    def test_read_contour_from_sdk_segments_and_report_partial_unknown_type(self):
        line = SimpleNamespace(SegmentType=1, X1=1, Y1=3, X2=5, Y2=3)
        unknown = SimpleNamespace(SegmentType=32)
        parts = [line, unknown]
        raw = SimpleNamespace(DrawingObjectParamType=-7, Style=2, Closed=False, Count=2,
                              Segment=parts.__getitem__)
        port = SimpleNamespace(cast=lambda obj, interface: obj)
        result = detail.read("contour", port, raw, None)
        self.assertEqual(result["style"], "Тонкая")
        self.assertFalse(result["closed"])
        self.assertEqual(result["segment_count"], 2)
        self.assertIn("segments", result["_warnings"])
        self.assertNotIn("segments", result)
        raw.Count = 1
        self.assertEqual(detail.read("contour", port, raw, None)["segments"],
                         [{"kind": "line", "start": [1, 3], "end": [5, 3]}])
        raw.DrawingObjectParamType = -2
        result = detail.read("contour", port, raw, None)
        self.assertNotIn("segments", result)
        self.assertIn("segments", result["_warnings"])

    def test_contour_edit_replaces_segments_within_the_same_native_object(self):
        class NativeContour:
            DrawingObjectParamType = -2
            DrawingObjectType = 26
            Reference = 140

            def __init__(self):
                self.parts = [SimpleNamespace(SegmentType=1, X1=1., Y1=1., X2=2., Y2=2.)]
                self.committed = None

            @property
            def Count(self):
                return len(self.parts)

            def Clear(self):
                self.parts.clear()
                return True

            def AddSegment(self, code):
                new = SimpleNamespace(SegmentType=code)
                self.parts.append(new)
                return new

            def Update(self):
                self.committed = [(s.X1, s.Y1, s.X2, s.Y2) for s in self.parts]
                return True

        port = SimpleNamespace(cast=lambda obj, interface: obj)
        raw = NativeContour()
        p, _ = detail.normalize("contour", {
            "style": "Тонкая", "segments": [{"kind": "line", "start": [3, 4], "end": [5, 6]}],
        }, IDENTITY)
        self.assertEqual(detail.update("contour", port, None, raw, p, {}), "140")
        self.assertEqual(raw.committed, [(3., 4., 5., 6.)])
        self.assertEqual(raw.Style, 2)
        self.assertEqual(raw.DrawingObjectParamType, -2)

    def test_angle_uses_supporting_lines_and_view_radius(self):
        _, props = detail.normalize("angular_dimension", {
            "center": [0, 0], "start": [-1, 0], "end": [2, -2],
            "position": [-3, 4], "clockwise": True,
        }, IDENTITY)
        self.assertEqual(props["radius"], 5)
        self.assertEqual(props["nominal_value"], 45)
        self.assertEqual(props["angle2_deg"], 315)
        self.assertNotIn("native_type", props)

    def test_break_manual_diameter_keeps_label_distinct_from_sdk_nominal(self):
        normalized, props = detail.normalize("break_line_dimension", {
            "start": [8, 12], "end": [3, 12], "position": [3, 5],
            "dimension_label": {"sign": 1, "auto_nominal": False, "nominal_text": "32"},
        }, IDENTITY)
        self.assertEqual(props["direction"], [0, -1])
        self.assertEqual(props["nominal_value"], 0)
        self.assertEqual(props["dimension_label"]["nominal_text"], "32")
        self.assertEqual(normalized["text_placement"], "automatic")

    def test_break_manual_value_required_without_axis(self):
        with self.assertRaises(CadError):
            detail.normalize("break_line_dimension", {
                "start": [8, 12], "end": [3, 12], "position": [3, 5],
            }, IDENTITY)

    def test_edit_contour_recovers_a_point_on_observed_major_arc(self):
        observed = {"style": "Основная", "closed": False, "segment_count": 1, "segments": [
            {"kind": "arc", "start": [5, 0], "end": [0, 5],
             "radius": 5, "center": [0, 0], "ccw": False},
        ]}
        changed = detail.edit_parameters("contour", observed, {"style": "Тонкая"})
        _, expected = detail.normalize("contour", changed, IDENTITY)
        self.assertFalse(expected["segments"][0]["ccw"])
        self.assertAlmostEqual(expected["segments"][0]["center"][0], 0)
        self.assertAlmostEqual(expected["segments"][0]["radius"], 5)

    def test_edit_numeric_size_rejects_an_associated_native_entity(self):
        with self.assertRaisesRegex(CadError, "ассоциативного"):
            detail.edit_parameters("break_line_dimension", {"has_base_object": True},
                                   {"dimension_label": {"sign": 1, "auto_nominal": False, "nominal_text": "32"}})

    def test_free_center_projects_axis_lengths_and_direction(self):
        rotated = Projection({"origin": [10, 20], "scale": 2, "angle_deg": 90}, VIEW)
        params, expected = detail.normalize_free_center({
            "center": [1, 2], "axes": ["horizontal"], "semi_axis_lengths": [5, 7],
        }, rotated)
        self.assertEqual(params["center"], [6, 22])
        self.assertEqual(params["angle_deg"], 90)
        self.assertEqual(expected["semi_axis_lengths"], [10, 14])
        self.assertFalse(expected["has_base_object"])

    def test_radial_shelf_preserves_the_side_opposite_the_radius_arrow(self):
        obj = SimpleNamespace()
        options = SimpleNamespace(TextPos=0)
        detail.put_radial_shelf(obj, options, SimpleNamespace(Scale=4), {
            "center": [1, 1], "radius": 0.5, "position": [1, 7], "angle_deg": 270,
        })
        self.assertEqual([obj.ShelfX, obj.ShelfY], [1, 7])
        self.assertEqual(obj.Angle, 270)
        self.assertEqual(options.TextPos, -26)
