"""Explicit hatch boundaries, through the planner and independent target-object reader."""
import copy
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from kompas_mcp24 import native_drawing as drawing
from kompas_mcp24.common import CadError
from kompas_mcp24.evidence import evaluate
from kompas_mcp24.planning import compile_plan
from kompas_mcp24.workflow_observations import rebind
from test_native import Entity, ObjectsOfType, TestPort, TestView


def fill():
    return {"id": "section", "op": "hatch", "hatch_style": 0, "sheet_angle": True, "area_hatch": True,
            "raw_step": 1.3, "raw_angle_deg": 45, "hatch_base": [1, 2],
            "boundary_loops": [[["line", [3, 0], [-3, 0]], ["arc", [-3, 0], [3, 0], [0, 0], 3, True]],
                               [["circle", [0, -1], .4]]]}


def planned(operation):
    return compile_plan({"frame": "view_mm", "view": "main", "operations": [operation]},
                        {"views": {"main": {"origin": [0, 0], "scale": 1, "angle_deg": 0}}},
                        drawing.capabilities())["operations"][0]


class Disposable(Entity):
    @property
    def Valid(self):
        return self in self._collection

    def Delete(self):
        self._collection.remove(self)
        return True

    def AddBoundaries(self, array, delete_source):
        if not isinstance(array, tuple) or not delete_source:
            raise ValueError("Expected a dispatch array and transfer of the newly built helpers.")
        if self._collection.view.reject:
            return False
        boundaries = []
        for helper in reversed(array):
            assert helper.Valid
            fields = {k: copy.deepcopy(v) for k, v in vars(helper).items()
                      if k in ("DrawingObjectType", "DrawingObjectParamType", "Reference", "X1", "Y1",
                               "X2", "Y2", "Xc", "Yc", "Radius", "Direction")}
            boundaries.append(Obj(**fields))
            helper.Delete()
        self.Boundaries = tuple(boundaries)
        return True


class Builders(ObjectsOfType):
    def Add(self, code=None):
        self.view.next_ref += 1
        return Disposable(self, self.type_number, self.view.next_ref)


class HatchBuildTests(unittest.TestCase):
    def test_plans_new_numeric_hatch_and_preserves_original_reference_contract(self):
        op = planned(fill())
        self.assertEqual((op["status"], op["writer"]), ("ready", "api"))
        for prop in ("boundary_loops", "hatch_style", "raw_step", "raw_angle_deg", "area_hatch", "sheet_angle", "hatch_base"):
            self.assertIn(prop, op["required"])
            self.assertEqual(op["readers"][prop], ["api"])
        with self.assertRaises(CadError):
            planned({**fill(), "outer": ["some.ref"], "seed": [0, 0]})
        for broken in ([[]], [[["line", [0, 0], [1, 1]]]], [[["circle", [0, 0], -1]]],
                       [[["circle", [0, 0], 1], ["circle", [4, 0], 1]]]):
            with self.subTest(broken=broken), self.assertRaises(CadError):
                planned({**fill(), "boundary_loops": broken})
        for bad in ({"sheet_angle": 1}, {"area_hatch": False}, {"hatch_style": 400}, {"raw_step": 0}):
            with self.subTest(bad=bad), self.assertRaises(CadError):
                planned({**fill(), **bad})

    def target(self):
        view = TestView()
        view.reject = False
        for collection, code in (("LineSegments", 1), ("Circles", 2), ("Arcs", 3), ("Hatches", 7)):
            builders = Builders(view, code)
            setattr(view, collection, builders)
            view.collections[collection] = builders
        bystander = view.Circles.Add()
        bystander.Xc, bystander.Yc, bystander.Radius = 0., -1., .4
        bystander.Update()
        return TestPort(), view, bystander

    def test_native_writer_consumes_only_its_new_curves_and_checks_all_rings_after_update(self):
        port, view, bystander = self.target()
        op = planned(fill())
        with patch("kompas_mcp24.native_hatch.dispatch_array", side_effect=tuple):
            ref = drawing.put_entity(port, view, op, {})
        hatch, = view.Hatches
        self.assertEqual((ref, view.ObjectCount, view.Circles[0]), (str(hatch.Reference), 2, bystander))

        def grade():
            props = drawing.properties(port, hatch, 7, view, lambda *args: self.fail(str(args)))
            observations = [{"property": key, "observed": props[key], "channel": "api", "evidence_ref": "read-target"}
                            for key in op["required"] if key in props]
            return evaluate(op["expected"], op["required"], observations, op["tolerances"], readers=op["readers"])["status"]

        self.assertEqual(grade(), "verified")
        self.assertEqual(len(hatch.Boundaries), 3)
        hole = next(edge for edge in hatch.Boundaries if edge.DrawingObjectType == 2)
        arc = next(edge for edge in hatch.Boundaries if edge.DrawingObjectType == 3)
        hole.Xc += 1e-6
        self.assertEqual(grade(), "verified")
        hole.Xc += .04
        self.assertEqual(grade(), "mismatch")
        hole.Xc = 0.
        arc.Direction = not arc.Direction
        self.assertEqual(grade(), "mismatch")
        arc.Direction = not arc.Direction
        for attribute, other in (("HatchAngle", 43.), ("Style", 2), ("Step", 1.8)):
            original = getattr(hatch, attribute)
            setattr(hatch, attribute, other)
            self.assertEqual(grade(), "mismatch")
            setattr(hatch, attribute, original)
        hatch.Boundaries = tuple(edge for edge in hatch.Boundaries if edge is not hole)
        self.assertEqual(grade(), "mismatch")

    def test_failed_boundary_transfer_cleans_only_owned_helpers(self):
        port, view, bystander = self.target()
        view.reject = True
        with patch("kompas_mcp24.native_hatch.dispatch_array", side_effect=tuple), self.assertRaises(CadError):
            drawing.put_entity(port, view, planned(fill()), {})
        self.assertEqual(view.Objects(0), (bystander,))

    def test_reference_failure_after_update_preserves_hatch_with_unknown_write_receipt(self):
        port, view, bystander = self.target()
        with patch("kompas_mcp24.native_hatch.dispatch_array", side_effect=tuple), \
             patch("kompas_mcp24.native_drawing.reference", side_effect=ValueError("lost reference")), \
             self.assertRaises(CadError) as raised:
            drawing.put_entity(port, view, planned(fill()), {})
        self.assertEqual(raised.exception.details["write_status"], "unknown")
        self.assertEqual((view.ObjectCount, view.Circles[0], len(view.Hatches)), (2, bystander, 1))

    def test_reopen_binds_one_measured_hatch_and_keeps_identical_candidates_ambiguous(self):
        op = planned(fill())
        row = {"view": "main", "properties": copy.deepcopy(op["expected"])}
        previous = {"section": {"status": "verified", "ref": "old", "object": row, "op": op}}
        snap = {"complete": True, "objects": {"new": copy.deepcopy(row)}}
        matched = rebind(previous, snap)["section"]
        self.assertEqual((matched["status"], matched["ref"]), ("rebound", "new"))
        snap["objects"]["other"] = copy.deepcopy(row)
        ambiguous = rebind(previous, snap)["section"]
        self.assertEqual((ambiguous["status"], ambiguous["ref"]), ("ambiguous", None))
