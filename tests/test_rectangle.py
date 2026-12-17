"""API7 rectangles tested with an in-memory object, no CAD application."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from kompas_mcp24 import edit_workflow, native_drawing, rectangle, tool_registry
from kompas_mcp24.common import CadError
from kompas_mcp24.logical_views import Projection, SHEET
from kompas_mcp24.planning import compile_plan
from test_native import TestView


IDENTITY = Projection(SHEET, SHEET)
PARAMS = {"origin": [10, 4], "width": 20, "height": 8, "angle_deg": -30, "style": "тонкая",
          "corners": [{"kind": "plain"}, {"kind": "chamfer", "l1": 2, "l2": 1},
                      {"kind": "fillet", "radius": 3}, {"kind": "plain"}]}


class Rectangle:
    DrawingObjectType = 35
    DrawingObjectParamType = -2
    LayerNumber = 7
    Reference = 88

    def __init__(self):
        self.corners = [(True, 0, 0., 0.)] * 4
        self.Update = Mock(return_value=True)
        self.Delete = Mock()
        self.SetCorner = Mock(side_effect=self.set_corner)

    def GetCorner(self, i):
        assert self.DrawingObjectParamType == -7
        return self.corners[i]

    def set_corner(self, i, code, l1, l2):
        assert self.DrawingObjectParamType == -7
        self.corners[i] = (True, code, l1, l2)
        return True


class RectangleTests(unittest.TestCase):
    def setUp(self):
        self.raw = Rectangle()
        self.view = TestView()
        self.view.Rectangles = SimpleNamespace(Add=Mock(return_value=self.raw))
        self.port = SimpleNamespace(cast=lambda obj, interface: obj)
        self.params, self.expected = rectangle.normalize("rectangle", PARAMS, IDENTITY)

    def create(self):
        return rectangle.create("rectangle", self.port, self.view, self.params, {})

    def test_logical_projection_scales_lengths_and_rotates_the_base_side(self):
        source = {"origin": [100, 50], "scale": 2, "angle_deg": 90}
        actual, expected = rectangle.normalize("rectangle", PARAMS, Projection(source, SHEET))
        self.assertEqual(actual, expected)
        self.assertEqual(actual["origin"], [92, 70])
        self.assertEqual((actual["width"], actual["height"], actual["angle_deg"]), (40, 16, 60))
        self.assertEqual(actual["corners"][1], {"kind": "chamfer", "l1": 4, "l2": 2})
        self.assertEqual(actual["corners"][2], {"kind": "fillet", "radius": 6})

    def test_signed_extent_is_preserved_in_view_coordinates(self):
        params, expected = rectangle.normalize("rectangle", {**PARAMS, "height": -4}, IDENTITY)
        self.assertEqual(params["height"], -4)
        self.assertEqual(expected["height"], -4)

    def test_invalid_inputs_are_rejected_before_creation(self):
        for patch in ({"width": 0}, {"height": True}, {"angle_deg": float("inf")}, {"origin": [1]},
                      {"style": "нет такого стиля"}, {"style": True}, {"style": -1},
                      {"corners": []}, {"corners": [{"kind": "fillet", "radius": 5}] * 4},
                      {"corners": [{"kind": "chamfer", "l1": 2}] * 4},
                      {"corners": [{"kind": "plain", "l1": 2}] * 4},
                      {"corners": [{"kind": "fillet", "radius": 0}] * 4}):
            with self.subTest(patch=patch), self.assertRaises(CadError):
                rectangle.normalize("rectangle", {**PARAMS, **patch}, IDENTITY)

    def test_creates_one_native_object_and_reads_back_all_corners(self):
        self.assertEqual(self.create(), "88")
        self.view.Rectangles.Add.assert_called_once_with()
        self.raw.Update.assert_called_once_with()
        self.assertEqual(self.raw.DrawingObjectParamType, -2)
        self.assertEqual((self.raw.X, self.raw.Y, self.raw.Angle, self.raw.Style), (10, 4, 330, 2))
        self.assertEqual(self.raw.corners[1:3], [(True, 1, 2., 1.), (True, 2, 3., 0.)])
        with native_drawing.temporary_view_matrix(self.raw, True):
            self.assertEqual(rectangle.read("rectangle", self.port, self.raw, self.view), self.expected)

    def test_partial_update_preserves_indexed_corners_and_custom_style(self):
        self.create()
        self.raw.Style = 111
        self.raw.SetCorner.reset_mock()
        self.assertEqual(rectangle.update("rectangle", self.port, self.view, self.raw, {"height": 15}, {}), "88")
        self.assertEqual((self.raw.Height, self.raw.Style, self.raw.DrawingObjectParamType), (15, 111, -2))
        self.raw.SetCorner.assert_not_called()
        with native_drawing.temporary_view_matrix(self.raw, True):
            saved = rectangle.read("rectangle", self.port, self.raw, self.view)
        merged = rectangle.edit_parameters("rectangle", saved, {"width": 22})
        updated, _ = rectangle.normalize("rectangle", merged, IDENTITY)
        self.assertEqual(updated["style"], 111)
        self.assertEqual(updated["corners"], self.expected["corners"])
        rectangle.update("rectangle", self.port, self.view, self.raw, {"corners": [{"kind": "plain"}] * 4}, {})
        self.assertEqual(self.raw.corners, [(True, 0, 0., 0.)] * 4)

    def test_failed_add_deletes_only_new_object_never_an_existing_edit_target(self):
        self.raw.SetCorner.side_effect = None
        self.raw.SetCorner.return_value = False
        with self.assertRaises(CadError):
            self.create()
        self.raw.Delete.assert_called_once_with()
        self.raw.Update.assert_not_called()
        self.raw.Update.return_value = False
        with self.assertRaises(CadError):
            rectangle.update("rectangle", self.port, self.view, self.raw, {"width": 12}, {})
        self.raw.Delete.assert_called_once_with()
        self.assertEqual(self.raw.DrawingObjectParamType, -2)

    def test_rejects_wrong_object_and_reference_changes(self):
        self.raw.DrawingObjectType = 1
        with self.assertRaises(CadError) as err:
            rectangle.update("rectangle", self.port, self.view, self.raw, {"height": 12}, {})
        self.assertEqual(err.exception.code, "invalid_target")
        self.raw.Update.assert_not_called()
        self.raw.DrawingObjectType = 35
        self.raw.Update.side_effect = lambda: setattr(self.raw, "Reference", 89) or True
        with self.assertRaises(CadError) as err:
            rectangle.update("rectangle", self.port, self.view, self.raw, {"height": 12}, {})
        self.assertEqual(err.exception.code, "native_identity_changed")

    def test_inventory_keeps_unreadable_corners_out_of_verified_scope(self):
        self.create()
        self.view.foreign = [self.raw]
        for corner in ((False, 0, 0, 0), (True, 98, 1, 2), (True, 2, float("nan"), 0)):
            self.raw.corners[2] = corner
            rows, warnings, _, listed, gaps = native_drawing.inventory(
                self.port, self.view, "main", restore_matrix=True)
            self.assertTrue(listed)
            self.assertEqual(gaps, {"88"})
            self.assertTrue(any(w.get("property") == "corners" for w in warnings))
            props = rows["88"]["properties"]
            self.assertEqual(props["native_type"], "rectangle")
            self.assertEqual(props["width"], 20)
            self.assertNotIn("corners", props)
            with self.assertRaises(CadError):
                rectangle.edit_parameters("rectangle", props, {"height": 9})

    def test_registered_operation_plans_an_api_write_with_complete_readback(self):
        self.assertEqual(tool_registry.type_names()[35], "rectangle")
        example = tool_registry.spec_for("rectangle")["example"]
        plan = compile_plan({"view": "main", "frame": "view_mm", "operations": [example]},
                            {"views": {"main": SHEET}}, native_drawing.capabilities())
        self.assertEqual(plan["status"], "ready", plan)
        op, = plan["operations"]
        self.assertEqual(op["writer"], "api")
        self.assertEqual(set(op["required"]), {"native_type", *rectangle.PARAMETERS})
        self.assertEqual(op["expected"]["corners"], [{"kind": "plain"}] * 4)
        cache = {}
        self.assertEqual(native_drawing.put_entity(self.port, self.view, op, {}, collection_cache=cache), "88")
        self.assertIn(("IDrawingContainer", "Rectangles"), cache)

    def test_edit_preflight_limits_setters_but_checks_the_full_native_shape(self):
        self.create()
        self.view.foreign = [self.raw]

        def snapshot():
            rows, _, _, listed, gaps = native_drawing.inventory(self.port, self.view, "main", restore_matrix=True)
            return {"objects": rows, "_channel": "api", "complete": listed and not gaps}

        state = {"id": "test", "revision": "r1", "snapshot": snapshot(),
                 "descriptor": {"mode": "shared", "instance": "api7", "views": {"main": SHEET}}}
        intent = edit_workflow._prepare(state, "88", "rectangle", {"width": 22},
                                        native_drawing.capabilities()["rectangle"], tool_registry.edit_entry("rectangle"))
        self.assertEqual(intent["op"]["params"], {"width": 22})
        self.assertEqual(intent["op"]["expected"]["corners"], self.expected["corners"])
        self.raw.Width = 22
        policy = {"readers": ["api"]}
        self.assertEqual(edit_workflow._observe(state, intent, snapshot(), policy)["status"], "verified")
        self.raw.corners[1] = (True, 1, 1, 2)
        self.assertEqual(edit_workflow._observe(state, intent, snapshot(), policy)["status"], "mismatch")
