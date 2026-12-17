"""A KOMPAS view owns a permanent type-89 marker, even in an empty drawing."""
import unittest
from types import SimpleNamespace

from kompas_mcp24.native_drawing import inventory
from test_native import TestPort, TestView


class OriginView(TestView):
    def __init__(self):
        super().__init__()
        self.Reference = 410
        self.LocalCoordinateSystems2D = SimpleNamespace(Count=0)
        self.foreign = [SimpleNamespace(DrawingObjectType=89, Reference=411, LayerNumber=0, Parent=self)]

    def Objects(self, type_number):
        # v24.0.7 includes the origin only in the all-objects enumeration.
        return super().Objects(0) if type_number == 0 else None

    def TransformPointToSheet(self, x, y):
        return True, -35.25 + 2 * x, 88.5 + 2 * y


class ViewOriginTests(unittest.TestCase):
    def test_native_origin_is_observed_at_the_sheet_position_of_its_own_view(self):
        view = OriginView()
        rows, warnings, _, listed, gaps = inventory(TestPort(), view, "detail", read_only=True)
        self.assertTrue(listed)
        self.assertEqual(gaps, set())
        self.assertEqual(warnings, [])
        self.assertEqual(rows["411"]["view"], "detail")
        self.assertEqual(rows["411"]["properties"], {
            "native_type": "coordinate_system_origin", "type_number": 89, "layer": 0,
            "view_ref": "410", "position": [0., 0.], "sheet_position_mm": [-35.25, 88.5],
        })

    def test_ambiguous_owner_local_system_or_failed_transform_stays_unobserved(self):
        for problem in ("other_owner", "local_system", "second_marker", "failed_transform"):
            with self.subTest(problem=problem):
                view = OriginView()
                if problem == "other_owner":
                    view.foreign[0].Parent = SimpleNamespace(Reference=412)
                if problem == "local_system":
                    view.LocalCoordinateSystems2D.Count = 1
                if problem == "second_marker":
                    view.foreign.append(SimpleNamespace(DrawingObjectType=89, Reference=420, LayerNumber=0, Parent=view))
                if problem == "failed_transform":
                    view.TransformPointToSheet = lambda x, y: (False, 0., 0.)
                rows, warnings, _, listed, gaps = inventory(TestPort(), view, "detail", read_only=True)
                self.assertTrue(listed)
                self.assertIn("411", gaps)
                self.assertNotIn("position", rows["411"]["properties"])
                self.assertTrue(any(w.get("object_ref") == "411" for w in warnings))
