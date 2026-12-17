"""Narrow interface doubles matching the v24.0.7 Automation type library.

IDrawingObject has no Style and IBranchs exposes indexed BranchX/BranchY.
Backed by one identity, its independent interface projections reject other members
on both read and write, just as generated win32com wrappers do.
"""
import unittest

from kompas_mcp24 import native_drawing as drawing
from test_native import Entity, TestView


class Interface:
    __slots__ = ("entity", "fields")

    def __init__(self, entity, fields):
        object.__setattr__(self, "entity", entity)
        object.__setattr__(self, "fields", fields.split())

    def __getattr__(self, name):
        if name not in self.fields:
            raise AttributeError(name)
        return getattr(self.entity, name)

    def __setattr__(self, name, value):
        if name not in self.fields:
            raise AttributeError(name)
        setattr(self.entity, name, value)


class Interfaces:
    fields = {
        "IDrawingObject":"DrawingObjectType DrawingObjectParamType Reference LayerNumber Update",
        "ILineSegment":"Style X1 Y1 X2 Y2",
        "ICircle":"Style Xc Yc Radius",
        "IArc":"Style X1 Y1 X2 Y2 X3 Y3 Xc Yc Radius Direction",
        "INurbsByPoints":"Style PointsBuildingType Closed PointsCount GetPointParam AddPointByParam",
        "IPositionLeader":"Positions ShelfVisible",
        "IBranchs":"BranchCount BranchX BranchY X0 Y0 AddBranchByPoint SetBranchX SetBranchY",
        "ICentreMarker":"BaseObject X Y Angle SignType SetSemiAxisAutoLength",
    }

    def cast(self, value, kind):
        if isinstance(value, Interface):
            value = value.entity
        if isinstance(value, Entity):
            return Interface(value, self.fields[kind])
        if isinstance(value, TestView) and kind in ("ISymbols2DContainer", "IDrawingContainer"):
            return value
        raise TypeError(kind)


class NativeInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.port = Interfaces()
        self.view = TestView()

    def read(self, entity, code):
        warnings = {}
        props = drawing.properties(self.port, entity, code, self.view, warnings.__setitem__, read_only=True)
        return props, warnings

    def test_style_read_uses_the_four_concrete_curve_interfaces(self):
        fixtures = (("LineSegments", 1),("Circles", 2),("Arcs", 3),("NurbsesByPoints", 80))
        for attribute, code in fixtures:
            with self.subTest(attribute=attribute):
                entity = getattr(self.view, attribute).Add()
                entity.Style = 5
                props, warnings = self.read(entity, code)
                self.assertNotIn("style", warnings)
                self.assertEqual(props["style"], "Для линии обрыва")

    def test_style_write_round_trips_each_concrete_curve_interface(self):
        inputs = (("line","LineSegments",{"start":[0, 0], "end":[2, 1]}),
                  ("circle","Circles",{"center":[2, 1], "radius":5}),
                  ("arc","Arcs",{"start":[0, 1], "through":[1, 2], "end":[2, 1]}),
                  ("spline","NurbsesByPoints",{"points":[[0, 0], [1, 2], [3, 4]]}))
        for kind, collection, params in inputs:
            with self.subTest(kind=kind):
                op = {"op":kind, "params":{**params, "style":"Осевая"}}
                drawing.put_entity(self.port, self.view, op, {})
                self.assertEqual(getattr(self.view, collection)[0].Style, 3)

    def test_arrow_tip_uses_the_indexed_endpoint_and_shelf_uses_separate_coordinates(self):
        params = {"tip":[8., 4.], "shelf":[-3., 2.], "text":"6"}
        drawing.put_entity(self.port, self.view, {"op":"position_leader","params":params}, {})
        leader = self.view.Leaders[0]
        leader.SetBranchY(0, 7.5)
        props, warnings = self.read(leader, 21)
        self.assertNotIn("tip", warnings)
        self.assertEqual(props["tip"], [8., 7.5])
        self.assertEqual(props["shelf"], [-3., 2.])
        self.assertEqual(props["text"], "6")

    def test_missing_center_base_object_has_no_invented_binding(self):
        marker = self.view.CentreMarkers.Add()
        marker.BaseObject = None
        marker.X, marker.Y, marker.SignType, marker.Angle = 1., 2., 2, 0.
        props, warnings = self.read(marker, 42)
        self.assertNotIn("target", props)
        self.assertNotIn("target", warnings)
        self.assertIs(props["has_base_object"], False)
        self.assertEqual(props["center"], [1., 2.])

    def test_center_marker_configures_each_local_semiaxis(self):
        circle = self.view.Circles.Add()
        circle.Update()
        for axes, want in ((["horizontal","vertical"], [0, 1, 2, 3]), (["vertical"], [0, 1])):
            with self.subTest(axes=axes):
                drawing.put_entity(self.port, self.view, {"op":"center_mark", "params":{
                    "center":[0., 0.], "target":"wire", "axes":axes}}, {"wire":str(circle.Reference)})
                marker = self.view.CentreMarkers[-1]
                self.assertEqual(marker.auto_axes, want)
