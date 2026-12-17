"""Native hatch scope using in-memory API7 boundary copies, without starting KOMPAS."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace as Obj
from unittest.mock import patch

from kompas_mcp24 import native_drawing as drawing
from kompas_mcp24.common import digest
from kompas_mcp24.native import NativeBackend, NativeSession
from kompas_mcp24.planning import compile_plan
from kompas_mcp24.workflow import Workflow
from kompas_mcp24.workflow_observations import compare_scope, scope
from test_native import TestDocument, TestPort
from test_native_interfaces import Interface


def copied(kind, **fields):
    return Obj(DrawingObjectType=kind, DrawingObjectParamType=-7, Reference=8500, **fields)


def circle(x, y, r):
    return copied(2, Xc=x, Yc=y, Radius=r)


def line(start, end):
    return copied(1, X1=start[0], Y1=start[1], X2=end[0], Y2=end[1])


def arc(start, end, clockwise):
    return copied(3, X1=start[0], Y1=start[1], X2=end[0], Y2=end[1],
                  Xc=0., Yc=0., Radius=3., Direction=clockwise)


def contour(*edges):
    return copied(26, Closed=True, Count=len(edges), TmpObjects=edges)


class BoundaryPort(TestPort):
    fields = {
        "IDrawingObject": "DrawingObjectType DrawingObjectParamType Reference LayerNumber Update",
        "IHatch": "X Y Side", "IHatchParam": "Style Step HatchAngle IsSheetAngle HatchType Width",
        "IBoundariesObject": "Boundaries", "IContour": "Closed Count TmpObjects",
        "ILineSegment": "Style X1 Y1 X2 Y2", "ICircle": "Style Xc Yc Radius",
        "IArc": "Style X1 Y1 X2 Y2 Xc Yc Radius Direction",
    }

    def cast(self, value, kind):
        if isinstance(value, Interface):
            value = value.entity
        return Interface(value, self.fields[kind]) if kind in self.fields else super().cast(value, kind)


class NativeHatchScopeTests(unittest.TestCase):
    def setUp(self):
        self.doc = TestDocument("in-memory")
        self.port = BoundaryPort()
        self.session = Obj(port=self.port, instance="test")
        self.state = {"doc": self.doc, "path": self.doc.PathName, "aliases": {}, "ref": "42"}
        self.descriptor = {"document_uid": "fixture"}

    def snap(self, *, read_only=False):
        return NativeSession.read_held(self.session, self.state, self.descriptor, read_only=read_only)

    def hatch(self, *boundaries):
        hatch = self.doc.view.Hatches.Add()
        hatch.Style, hatch.Step, hatch.HatchAngle, hatch.IsSheetAngle = 0, 1.25, 45., True
        hatch.HatchType, hatch.X, hatch.Y = True, 1., 1.
        hatch.Boundaries = boundaries
        hatch.Update()
        return hatch

    def test_copy_geometry_is_observed_without_claiming_the_identity_of_a_coincident_source(self):
        source = self.doc.view.Circles.Add()
        source.Xc, source.Yc, source.Radius = 0., 0., 7.
        source.Update()
        outer = circle(0, 0, 7)
        outer.Reference = source.Reference
        hole = circle(1, 0, 2)
        hatch = self.hatch(hole, outer)
        first = self.snap()
        props = first["objects"][str(hatch.Reference)]["properties"]
        self.assertTrue(first["scope_complete"], first["warnings"])
        self.assertTrue(first["complete"])
        self.assertTrue(first["coverage_localized"])
        self.assertEqual(first["unobserved_refs"], [])
        self.assertNotIn("outer", props)
        self.assertNotIn("islands", props)
        self.assertTrue(any(w.get("property") == "outer/islands" for w in first["warnings"]))

        hatch.Boundaries = (circle(-0., 0, 7), circle(1, 0, 2))
        hatch.Boundaries[0].Reference += 500
        self.assertEqual(digest(scope(self.snap())), digest(scope(first)))

        hatch.Boundaries[1].Xc = 1.1  # Same count and outside extents.
        changed = self.snap()
        self.assertTrue(changed["scope_complete"])
        self.assertEqual(compare_scope(first, changed), {"added": [], "removed": [], "changed": [str(hatch.Reference)]})

    def test_rotating_and_reversing_edges_preserves_the_ring_but_replacing_its_arc_sweep_is_detected(self):
        left, right = (-3., 0.), (3., 0.)
        hatch = self.hatch(contour(arc(left, right, True), line(right, left)), circle(0, 0, 9))
        first = self.snap()
        self.assertTrue(first["scope_complete"], first["warnings"])
        hatch.Boundaries = (circle(0, 0, 9), contour(line(left, right), arc(right, left, False)))
        reordered = self.snap()
        self.assertEqual(digest(scope(first)), digest(scope(reordered)))

        hatch.Boundaries[1].TmpObjects[1].Direction = True
        self.assertEqual(compare_scope(reordered, self.snap())["changed"], [str(hatch.Reference)])

    def test_flat_unordered_segments_form_complete_separate_loops_and_keep_exact_coordinates(self):
        a, b, c, d = (0., 0.), (4., 0.), (4., 3.), (0., 3.)
        hatch = self.hatch(line(a, b), line(c, d), circle(1, 1, .5), line(a, d), line(c, b))
        first = self.snap()
        self.assertTrue(first["scope_complete"], first["warnings"])
        hatch.Boundaries = (line(d, c), line(b, c), circle(1, 1, .5), line(b, a), line(d, a))
        self.assertEqual(digest(scope(self.snap())), digest(scope(first)))
        # Both ends move together by much less than the tolerance used to join endpoints.
        hatch.Boundaries[0].Y1 += 1e-10
        hatch.Boundaries[4].Y1 += 1e-10
        self.assertEqual(compare_scope(first, self.snap())["changed"], [str(hatch.Reference)])

    def test_band_width_and_side_are_part_of_the_observed_hatch(self):
        hatch = self.hatch(circle(0, 0, 7))
        hatch.HatchType, hatch.Width, hatch.Side = False, .5, True
        first = self.snap()
        self.assertTrue(first["scope_complete"], first["warnings"])
        hatch.Width = .75
        second = self.snap()
        self.assertEqual(compare_scope(first, second)["changed"], [str(hatch.Reference)])
        hatch.Side = False
        self.assertEqual(compare_scope(second, self.snap())["changed"], [str(hatch.Reference)])

    def test_missing_unsupported_open_and_ambiguous_boundaries_localize_only_to_their_hatches(self):
        self.hatch(circle(0, 0, 10))
        incomplete = contour(circle(1, 1, 1))
        incomplete.Count = 2
        marked_open = contour(circle(1, 1, 1))
        marked_open.Closed = False
        degenerate_arc = arc((-3, 0), (3, 0), True)
        degenerate_arc.Radius = 2
        a, b, c = (0, 0), (1, 0), (1, 1)
        bad = [self.hatch(), self.hatch(circle(0, 0, 0)), self.hatch(copied(32)), self.hatch(incomplete),
               self.hatch(marked_open), self.hatch(line(a, b)), self.hatch(degenerate_arc, line((3, 0), (-3, 0))),
               self.hatch(line(a, b), line(b, c), line(c, a), line(b, a))]
        self.doc.view.foreign.append(Obj(DrawingObjectType=45, Reference=710, LayerNumber=7))
        before = self.snap()
        self.assertTrue(before["complete"])
        self.assertFalse(before["scope_complete"])
        self.assertTrue(before.get("coverage_localized"))
        self.assertEqual(before["unobserved_refs"], sorted(["710", *(str(h.Reference) for h in bad)]))
        for hatch in bad:
            props = before["objects"][str(hatch.Reference)]["properties"]
            self.assertNotIn("boundary_loops", props)
            self.assertNotIn("islands", props)

    def test_unreadable_coordinates_on_a_known_curve_are_localized(self):
        bad = self.doc.view.Circles.Add()
        bad.Xc, bad.Yc = 0., 2.
        bad.Update()
        self.hatch(circle(0, 0, 7))
        snap = self.snap()
        self.assertTrue(snap["complete"])
        self.assertFalse(snap["scope_complete"])
        self.assertTrue(snap.get("coverage_localized"))
        self.assertEqual(snap["unobserved_refs"], [str(bad.Reference)])

    def test_missing_active_view_is_global_even_when_all_refs_were_enumerated(self):
        hatch = self.hatch(copied(32))
        del self.doc.ViewsAndLayersManager.Views.ActiveView
        snap = self.snap()
        self.assertTrue(snap["complete"])
        self.assertFalse(snap["scope_complete"])
        self.assertFalse(snap["coverage_localized"])
        self.assertEqual(snap["unobserved_refs"], [str(hatch.Reference)])

    def test_sheet_inventory_is_reread_with_the_objects(self):
        self.doc.LayoutSheets = Obj(Count=1)
        self.assertEqual(self.snap().get("sheets"), [{"number": 1, "name": "Лист 1"}])
        self.doc.LayoutSheets.Count = 2
        self.assertEqual([s["number"] for s in self.snap()["sheets"]], [1, 2])

    def test_document_change_date_invalidates_scope_when_changed_flag_stays_set(self):
        self.doc.Changed = True
        self.doc.LastChangeDate = 47000.125
        first = self.snap()
        self.doc.LastChangeDate += 1 / 86400
        second = self.snap()
        self.assertEqual(compare_scope(first, second), {"added": [], "removed": [], "changed": []})
        self.assertNotEqual(digest(scope(first)), digest(scope(second)))

    def test_unreadable_type_keeps_its_reference_in_the_complete_object_list(self):
        self.doc.view.foreign.append(Obj(Reference=777))
        snap = self.snap()
        self.assertTrue(snap["complete"])
        self.assertIn("777", snap["objects"])
        self.assertFalse(snap["scope_complete"])
        self.assertTrue(snap["coverage_localized"])
        self.assertEqual(snap["unobserved_refs"], ["777"])

    def test_an_explicitly_detached_base_is_observable_but_a_failed_base_read_is_not(self):
        dim = self.doc.view.RadialDimensions.Add()
        dim.Xc, dim.Yc, dim.Radius = 1., 2., 3.
        dim.Angle, dim.ShelfX, dim.ShelfY, dim.NominalValue = 45., 4., 5., 3.
        dim.TextType, dim.ShelfDirection, dim.ArrowPos = 2, 1, 2
        dim.BaseObject = None
        dim.Update()
        marker = self.doc.view.CentreMarkers.Add()
        marker.X, marker.Y, marker.SignType, marker.Angle = 1., 2., 2, 0.
        marker.SemiAxisLength = (8., 7., 6., 5.).__getitem__
        marker.BaseObject = None
        marker.Update()
        snap = self.snap()
        self.assertTrue(snap["scope_complete"], snap["warnings"])
        for obj in (dim, marker):
            props = snap["objects"][str(obj.Reference)]["properties"]
            self.assertNotIn("target", props)
            self.assertIs(props["has_base_object"], False)
        del dim.BaseObject
        self.assertEqual(self.snap()["unobserved_refs"], [str(dim.Reference)])

    def test_incomplete_enumeration_cannot_localize_every_gap(self):
        hatch = self.hatch(copied(32))
        self.doc.view.inventory_error = True
        snap = self.snap()
        self.assertFalse(snap["complete"])
        self.assertFalse(snap["scope_complete"])
        self.assertIs(snap.get("coverage_localized"), False)
        self.assertEqual(snap["unobserved_refs"], [str(hatch.Reference)])

    def test_passive_boundary_reading_leaves_unconfirmed_coordinate_mode_untouched(self):
        edge = circle(1, 2, 3)
        edge.DrawingObjectParamType = -2
        hatch = self.hatch(edge)
        plain_view = self.snap(read_only=True)
        self.assertTrue(plain_view["scope_complete"], plain_view["warnings"])
        self.doc.view.X = 100.
        translated = self.snap(read_only=True)
        self.assertEqual(edge.DrawingObjectParamType, -2)
        self.assertFalse(translated["scope_complete"])
        self.assertEqual(translated["unobserved_refs"], [str(hatch.Reference)])

    def test_sheet_coordinates_with_a_nonidentity_scale_are_never_claimed_as_view_coordinates(self):
        edge = circle(2e12, 0., 3.)
        edge.DrawingObjectParamType = -2
        hatch = self.hatch(edge)
        self.doc.view.Scale = 1. + 5e-10
        snap = self.snap(read_only=True)
        self.assertFalse(snap["scope_complete"])
        self.assertEqual(snap["unobserved_refs"], [str(hatch.Reference)])

    def test_selected_native_hatch_verifies_allows_its_dependent_and_goes_stale_when_its_island_moves(self):
        directory = TemporaryDirectory(prefix="test-native-hatch-ui-")
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        open_fixture = self.port.Documents.Open

        def select(*args):
            self.port.ActiveDocument = open_fixture(*args)
            self.port.ActiveDocument.LayoutSheets = Obj(Count=1)
            return self.port.ActiveDocument

        self.port.Documents.Open = select
        launch = patch("kompas_mcp24.native.WindowsPort.start", return_value=self.port)
        launch.start()
        self.addCleanup(launch.stop)
        backend = NativeBackend(root, trial=True)
        self.addCleanup(backend.close)
        flow = Workflow(root / "journal", backend)
        doc_id = flow.document("create", str(root / "synthetic.cdw"))["document_id"]
        self.doc = self.port.ActiveDocument
        self.hatch(circle(-10, 0, 2))   # Fully observed pre-existing neighbour.
        self.assertTrue(flow.inspect(doc_id)["scope_complete"])
        ops = [{"id": "outer", "op": "circle", "center": [0, 0], "radius": 7},
               {"id": "hole", "op": "circle", "center": [1, 0], "radius": 2},
               {"id": "fill", "op": "hatch", "outer": ["outer"], "islands": [["hole"]],
                "seed": [4, 0], "spacing_mm": 1.25, "angle_deg": 45},
               {"id": "next", "op": "line", "start": [10, 2], "end": [11, 2],
                "group": "next", "depends_on": ["fill"]}]
        plan = flow.plan(doc_id, {"view": "main", "frame": "view_mm", "operations": ops})
        pending = flow.apply(doc_id, plan["plan_id"], plan["revision"], "create-section")
        self.assertEqual(pending["status"], "ui_required")
        self.assertEqual(pending["step"]["operation"], "fill")
        outer, hole = (str(c.Reference) for c in self.doc.view.Circles)
        hatch = self.hatch(circle(0, 0, 7), circle(1, 0, 2))
        readings = [{"property": field, "channel": "ui_properties", "field": field,
                     "reselected": True, "evidence_ref": "fixture-panel-" + field, "observed": value}
                    for field, value in (("outer", [outer]), ("islands", [[hole]]))]
        done = flow.resume(pending["token"], {"document_id": doc_id, "instance": pending["step"]["instance"],
                           "view": "main", "object_ref": str(hatch.Reference),
                           "phase": "post_selection", "observations": readings})
        self.assertEqual(done["status"], "verified")
        step = flow.apply(doc_id, plan["plan_id"], done["revision"], "next-step", "next")
        self.assertEqual(step["operations"][0]["write_status"], "applied")
        self.assertEqual(self.doc.view.LineSegments.Count, 1)
        hatch.Boundaries[1].Xc += .25
        changed = flow.inspect(doc_id, targets=["fill", "next"])
        self.assertNotEqual(changed["revision"], step["revision"])
        self.assertEqual(changed["objects"]["fill"]["status"], "stale")
        self.assertIn(changed["objects"]["next"]["status"], {"stale", "blocked_dependency"})

    def test_leader_target_and_containment_require_a_ui_reader(self):
        circle_op = {"id": "body", "op": "circle", "center": [0, 0], "radius": 3}
        leader_op = {"id": "pos", "op": "position_leader", "tip": [0, 1], "shelf": [4, 5],
                     "text": "6", "target": "body"}
        payload = {"view": "main", "frame": "view_mm", "operations": [circle_op, leader_op]}
        meta = {"views": {"main": {"origin": [0, 0], "scale": 1, "angle_deg": 0}}}
        caps = drawing.capabilities()
        blocked = compile_plan(payload, meta, caps, {"readers": ["api"]})
        self.assertEqual(blocked["status"], "blocked_unverifiable")
        pos = blocked["operations"][1]
        self.assertEqual(pos["readers"]["target"], [])
        self.assertEqual(pos["readers"]["tip_in_target"], [])
        self.assertIn("api", pos["readers"]["tip"])
        normal = compile_plan(payload, meta, caps)
        self.assertEqual(normal["status"], "ready")
        self.assertEqual(normal["operations"][1]["readers"]["target"], ["ui_properties"])

    def test_unknown_style_routes_to_ui_and_every_advertised_native_style_can_be_written(self):
        meta = {"views": {"main": {"origin": [0, 0], "scale": 1, "angle_deg": 0}}}
        caps = drawing.capabilities()
        for kind, params in (("line", {"start": [1, 0], "end": [4, 2]}),
                             ("circle", {"center": [0, 0], "radius": 3}),
                             ("arc", {"start": [0, 1], "through": [1, 2], "end": [2, 1]}),
                             ("spline", {"points": [[0, 0], [1, 2], [4, 1]]})):
            with self.subTest(kind=kind):
                op = {"id": "obj", "op": kind, **params, "style": "Стиль рабочего чертежа"}
                payload = {"view": "main", "frame": "view_mm", "operations": [op]}
                self.assertEqual(compile_plan(payload, meta, caps)["operations"][0]["writer"], "ui")
                for style in drawing.STYLES.values():
                    self.assertIn(style, caps[kind]["api_styles"])
                    self.assertEqual(drawing.STYLES[drawing.named_style(style)], style)
                self.assertNotIn(op["style"], caps[kind]["api_styles"])


if __name__ == "__main__":
    unittest.main()
