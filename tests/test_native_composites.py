"""No live CAD. Match v24's distinct text cell and numerical tolerance projections."""

import copy
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import Mock

from kompas_mcp24 import native_drawing as drawing, edit_workflow, tolerance, tool_registry
from kompas_mcp24.common import CadError
from kompas_mcp24.logical_views import SHEET
from kompas_mcp24.native_shared import SharedPort, SharedBackend
from kompas_mcp24.native_windows import api7_cast
from kompas_mcp24.planning import compile_plan
from kompas_mcp24.workflow import region_intersects
from kompas_mcp24.workflow_observations import annotation_summary, check_annotations
from test_native import TestView, TestPort


def frame():
    cells = [Obj(Text=Obj(Str=value)) for value in ("@25~", "0,05", "Г")]
    return Obj(Reference=1, LayerNumber=3, DrawingObjectType=24, DrawingObjectParamType=-7,
               Table=Obj(RowsCount=1, ColumnsCount=3, Cell=lambda row, col: cells[col]),
               Sign=25, Vertical=False, BasePointPos=2, PrefixSign=0, SuffixSign=0,
               BaseValue1=Obj(Str="Г"), BaseValue2=Obj(Str=""), BaseSign1=0, BaseSign2=0, Value="0,05",
               X0=80, Y0=80, BranchCount=1, BranchPoints=lambda i: (55, 80),
               BranchPointsCount=lambda i: 1, GetBaseObject=lambda i: None, BranchPos=lambda i: 2,
               ToleranceArrowType=lambda i: 1, AdditionalSignsCount=lambda i: 0, Update=Mock(return_value=True))


def thread(*children):
    return Obj(Reference=2, LayerNumber=0, DrawingObjectType=27, DrawingObjectParamType=-7,
               Name="Наружная резьба", LibraryName="Library", Command=76, UsePlacement=True,
               GetPlacement=lambda: (True, 1, 2, 270, False), UserParams=memoryview(b"private"),
               Objects=lambda n: children)


def snapshot(*objects):
    view = TestView()
    view.foreign.extend(objects)
    rows, warnings, _, listed, gaps = drawing.inventory(TestPort(), view, "main", read_only=True)
    return {"objects": rows, "_channel": "api", "inventory_complete": listed, "complete": listed and not gaps,
            "unobserved_refs": sorted(gaps), "warnings": warnings, "views": {"main": SHEET}}


def prepare(snap, ref, kind, patch):
    state = {"id": "test", "revision": "r1", "snapshot": snap,
             "descriptor": {"mode": "shared", "instance": "api7", "views": snap["views"]}}
    intent = edit_workflow._prepare(state, ref, kind, patch, drawing.capabilities()[kind],
                                    tool_registry.edit_entry(kind))
    return state, intent


class CompositeTests(unittest.TestCase):
    def test_tolerance_plan_agrees_with_independent_native_sign_and_table(self):
        plan = compile_plan({"view": "main", "frame": "view_mm", "operations": [tolerance.TOOLS["tolerance"]["example"]]},
                            {"views": {"main": SHEET}}, drawing.capabilities())
        self.assertEqual(plan["status"], "ready")
        props = snapshot(frame())["objects"]["1"]["properties"]
        for key, value in plan["operations"][0]["expected"].items():
            self.assertEqual(props[key], value)
        self.assertEqual(props["cells"], [["@25~", "0,05", "Г"]])

    def test_tolerance_edit_requires_raw_value_and_rendered_cell_and_keeps_supports(self):
        obj = frame()
        obj.GetBaseObject = lambda i: Obj(Reference=92)
        state, intent = prepare(snapshot(obj), "1", "tolerance", {"value": "0,08"})

        def status():
            return edit_workflow._observe(state, intent, snapshot(obj), {"readers": ["api"]})["status"]

        obj.Value = "0,08"
        self.assertEqual(status(), "mismatch")
        tolerance.update("tolerance", TestPort(), None, obj, {"value": "0,08"}, {})
        self.assertEqual(status(), "verified")
        obj.GetBaseObject = lambda i: None
        self.assertEqual(status(), "mismatch")
        obj.Update.assert_called_once()

    def test_no_lossy_edit_of_multiline_decorated_or_incomplete_tolerance(self):
        for field in ("prefix", "sign", "rows", "cell", "points", "missing"):
            with self.subTest(field=field):
                obj = frame()
                if field == "prefix":
                    obj.PrefixSign = 2
                if field == "sign":
                    obj.AdditionalSignsCount = lambda i: 1
                if field == "rows":
                    obj.Table.RowsCount = 2
                if field == "cell":
                    obj.Table.Cell(0, 1).Text.Str = "reference"
                if field == "points":
                    obj.BranchPointsCount = lambda i: 3
                if field == "missing":
                    obj.Table.Cell = None
                with self.assertRaises(CadError):
                    prepare(snapshot(obj), "1", "tolerance", {"value": "0,03"})
                obj.Update.assert_not_called()

    def test_macro_members_belong_to_parent_and_change_its_snapshot(self):
        circle = Obj(Reference=3, LayerNumber=0, DrawingObjectType=2, DrawingObjectParamType=-7,
                     Xc=0, Yc=0, Radius=8, Style=1)
        macro = thread(circle)
        before = snapshot(frame(), macro)
        self.assertTrue(before["complete"])
        self.assertEqual(set(before["objects"]), {"1", "2"})
        props = before["objects"]["2"]["properties"]
        self.assertEqual(props["members"]["3"]["radius"], 8)
        self.assertEqual(props["angle_deg"], 270)
        self.assertNotIn("private", str(props))
        summary = annotation_summary(before["objects"])
        self.assertEqual(check_annotations(summary, {"macros": 1, "tolerances": 1}, True)["status"], "verified")
        circle.Style = 2
        after = snapshot(frame(), macro)
        self.assertNotEqual(before["objects"]["2"], after["objects"]["2"])
        macro.UserParams = b"changed"
        self.assertNotEqual(after["objects"]["2"], snapshot(macro)["objects"]["2"])

    def test_macro_gaps_and_cycles_block_sibling_edit(self):
        unknown = Obj(Reference=3, LayerNumber=0, DrawingObjectType=987, DrawingObjectParamType=-7)
        for obj in (thread(), thread(unknown), thread(thread()), thread(unknown, unknown)):
            snap = snapshot(obj, frame())
            self.assertTrue(snap["inventory_complete"])
            self.assertFalse(snap["complete"])
            self.assertEqual(snap["unobserved_refs"], ["2"])
            with self.assertRaisesRegex(CadError, "состав"):
                prepare(snap, "1", "tolerance", {"value": "0,2"})

    def test_automatic_dimension_may_slide_only_along_the_same_dimension_line(self):
        snap = snapshot()
        d = {"native_type": "dimension", "type_number": 9, "kind": "linear", "line_offset_mm": 4,
             "position": [3, 4], "nominal_value": 15, "arrow_type1": "arrow", "arrow_type2": "arrow",
             "dimension_layout": {"text_placement": "automatic"},
             "dimension_label": {"auto_nominal": True, "sign": 1, "prefix": "", "suffix": "", "text_under": ""}}
        snap["objects"]["4"] = {"view": "main", "properties": d}
        state, intent = prepare(snap, "4", "dimension", {"dimension_label": {"suffix": "*"}})
        after = copy.deepcopy(snap)
        fields = after["objects"]["4"]["properties"]
        fields.update(position=[5, 4])
        fields["dimension_label"]["suffix"] = "*"
        policy = {"readers": ["api"]}
        self.assertEqual(edit_workflow._observe(state, intent, after, policy)["status"], "verified")
        fields["line_offset_mm"] += 1
        self.assertEqual(edit_workflow._observe(state, intent, after, policy)["status"], "mismatch")
        d["dimension_layout"]["text_placement"] = "manual"
        _, manual = prepare(snap, "4", "dimension", {"arrow_type1": "none"})
        self.assertIn("position", manual["protected"])

    def test_extra_free_branch_preserves_prior_support_and_cannot_drop_a_bound_one(self):
        snap = snapshot()
        leader = {"native_type": "leader", "type_number": 20, "shelf": [12, 4], "branches": [[[2, 1]]],
                  "branch_base_refs": ["52"], "branch_from_start": [False], "parallel": False}
        snap["objects"]["10"] = {"view": "main", "properties": leader}
        branches = [[[2, 1]], [[3, 5]]]
        _, intent = prepare(snap, "10", "leader", {"branches": branches})
        self.assertEqual(intent["op"]["params"]["branch_from_start"], [False, True])
        self.assertEqual(intent["protected"]["branch_base_refs"], ["52", None])
        leader.update(branches=branches, branch_from_start=[False, True], branch_base_refs=["52", "54"])
        with self.assertRaisesRegex(CadError, "привязку"):
            prepare(snap, "10", "leader", {"branches": [[[2, 1]]]})

    def test_signed_rectangle_rotated_region_filter(self):
        obj = {"properties": {"native_type": "rectangle", "origin": [10, 4], "width": 10,
                              "height": -4, "angle_deg": 90}}
        self.assertTrue(region_intersects(obj, [12, 6, 13, 7]))
        self.assertFalse(region_intersects(obj, [5, 6, 6, 7]))

    def test_reference_is_read_once_and_requires_a_positive_integer(self):
        class Counted:
            calls = 0

            @property
            def Reference(self):
                self.calls += 1
                return 24

        obj = Counted()
        self.assertEqual(drawing.reference(obj), "24")
        self.assertEqual(obj.calls, 1)
        for invalid in (False, 1.5, 0, -1):
            with self.assertRaises(ValueError):
                drawing.reference(Obj(Reference=invalid))

    def test_unrelated_dispatch_always_queries_the_interface(self):
        desktop = Mock()
        item = Obj(Reference=1)
        api7_cast(desktop, item, "IDrawingObject")
        desktop.com.CastTo.assert_called_once_with(item, "IDrawingObject")

    def test_marked_up_cell_cannot_be_replaced_by_a_plain_number(self):
        obj = frame()
        obj.Value = obj.Table.Cell(0, 1).Text.Str = "@foo~"
        with self.assertRaises(CadError):
            prepare(snapshot(obj), "1", "tolerance", {"value": "0,05"})

    def test_failed_start_releases_only_a_proven_hidden_empty_application(self):
        from unittest.mock import patch
        from test_native_windows import Desktop

        for visible, active, expected in ((False, None, True), (True, None, False), (False, object(), False)):
            desktop = Desktop([set(), set(), {101}])
            desktop.app.MainWindowHandle = 45
            desktop.app.Visible = visible
            desktop.app.GetSystemVersion = lambda: (True, 20, 0, 0, 0)
            port = SharedPort.bind(desktop, Obj(IsWindowEnabled=lambda hwnd: True), allow_launch=True, private=True)
            desktop.app.ActiveDocument = active
            backend = SharedBackend(".", private=True)
            with patch.object(SharedPort, "start", return_value=port), self.assertRaises(CadError):
                backend._start_session("open_document", ("test.cdw", True, {}))
            self.assertEqual(desktop.exited, expected)

    def test_private_guard_never_queries_the_rot_or_attaches(self):
        desktop = Mock()
        desktop.pids.return_value = {123}
        with self.assertRaises(CadError):
            SharedPort.bind(desktop, None, allow_launch=True, private=True)
        desktop.com.GetActiveObject.assert_not_called()
        desktop.launch.assert_not_called()
        backend = SharedBackend(".", private=True)
        with self.assertRaises(CadError):
            backend.open_document("owner.cdw", False, {"shared_document": True})
        with self.assertRaises(CadError):
            backend.observe_ui_target("owner.cdw")
        self.assertIsNone(backend._executor)
        for spec in backend.capabilities().values():
            self.assertNotIn("ui", spec["writers"])
            for channels in spec["readers"].values():
                self.assertNotIn("ui_properties", channels)
