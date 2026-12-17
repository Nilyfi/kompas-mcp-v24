"""Native adapter exercised only with independent, in-memory Automation doubles."""
import base64
import io
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import patch

from kompas_mcp24.common import CadError
from kompas_mcp24.workflow import Workflow


class Collection(list):
    Count = property(len)

    def Item(self, index):
        return self[index]


class Entity:
    def __init__(self, collection, type_number, index):
        self._collection = collection
        self.DrawingObjectType = type_number
        self.Reference = index
        self.DrawingObjectParamType = -7
        self.Style = 1
        self.LayerNumber = 0
        self._points = []
        self.Positions = Obj(Str="")
        self.BranchCount = 0
        self._tip = []
        self.auto_axes = []

    def SetSemiAxisAutoLength(self, axis, auto):
        if auto:
            self.auto_axes.append(axis)

    @property
    def PointsCount(self):
        return len(self._points)

    def AddPointByParam(self, index, x, y, constraint, length, angle, curvature):
        self._points.insert(index, (True, x, y, constraint, length, angle, curvature))
        return True

    def GetPointParam(self, index):
        return self._points[index]

    def AddBranchByPoint(self, index, x, y):
        if index != 0 or self.BranchCount:
            return False
        self.BranchCount = 1
        self._tip = [x, y]
        return True

    def BranchX(self, index):
        assert index == 0
        return self._tip[0]

    def BranchY(self, index):
        assert index == 0
        return self._tip[1]

    def SetBranchX(self, index, x):
        assert index == 0
        self._tip[0] = x

    def SetBranchY(self, index, y):
        assert index == 0
        self._tip[1] = y

    def Update(self):
        if self not in self._collection:
            self._collection.append(self)
        return True

    def InitDefaultValues(self):
        return None


class ObjectsOfType(Collection):
    def __init__(self, view, type_number):
        super().__init__()
        self.view, self.type_number = view, type_number

    def Add(self, code=None):
        self.view.next_ref += 1
        return Entity(self, self.type_number if code is None else code, self.view.next_ref)


class TestView:
    def __init__(self):
        self.Number, self.Name = 0, "Системный вид"
        self.X, self.Y, self.Scale, self.Angle = 0., 0., 1., 0.
        self.next_ref = 100
        self.foreign = []
        self.inventory_error = False
        self.collections = {}
        for key, code in (("LineSegments", 1), ("Circles", 2), ("Arcs", 3),
                          ("Hatches", 7), ("LineDimensions", 9), ("DiametralDimensions", 13),
                          ("RadialDimensions", 14), ("CentreMarkers", 42),
                          ("NurbsesByPoints", 80), ("Leaders", 30)):
            self.collections[key] = ObjectsOfType(self, code)
            setattr(self, key, self.collections[key])

    @property
    def ObjectCount(self):
        return sum(map(len, self.collections.values())) + len(self.foreign)

    def Objects(self, type_number):
        if self.inventory_error:
            raise RuntimeError("object table inaccessible")
        assert type_number == 0
        return tuple(self.foreign + [obj for items in self.collections.values() for obj in items])


class TestDocument:
    DocumentType = 1
    Changed = False
    Reference = 42

    def __init__(self, filename):
        self.PathName = filename
        self.LayoutSheets = Collection([Obj()])
        self.view = TestView()
        self.ViewsAndLayersManager = Obj(Views=Collection([self.view]))
        self.ViewsAndLayersManager.Views.ActiveView = self.view

    def SaveAs(self, filename):
        self.PathName = filename
        self.Save()

    def Save(self):
        Path(self.PathName).write_bytes(b"fake-private-geometry")
        self.Changed = False

    def Close(self, options):
        return True


class Documents(Collection):
    def Open(self, path, visible, readonly):
        doc = TestDocument(path)
        self.append(doc)
        return doc

    def Add(self, kind, visible):
        assert kind == 1
        return self.Open("", visible, False)


class TestPort:
    def __init__(self):
        self.app = self
        self.Documents = Documents()
        self.Version = (True, 24, 0, 0, 42)
        self.pid = 12345
        self.threads = []
        self.interfaces = []
        self.ActiveDocument = None

    def pump(self):
        self.threads.append(threading.get_ident())

    def verify(self):
        self.threads.append(threading.get_ident())

    def cast(self, obj, interface):
        self.interfaces.append(interface)
        if interface == 'IHatche':
            raise RuntimeError("unknown interface")
        return obj

    def GetSystemVersion(self):
        return self.Version

    def close(self, *, startup_error=None):
        self.threads.append(threading.get_ident())
        self.startup_error = startup_error


class NativeTests(unittest.TestCase):
    def setUp(self):
        from kompas_mcp24.native import NativeBackend
        temporary = tempfile.TemporaryDirectory(prefix="test-native-mcp24-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.port = TestPort()
        capture = self.port
        docs = capture.Documents
        original = docs.Open

        def select(*args):
            capture.ActiveDocument = original(*args)
            return capture.ActiveDocument

        docs.Open = select
        start = patch("kompas_mcp24.native.WindowsPort.start", return_value=capture)
        self.start = start.start()
        self.addCleanup(start.stop)
        self.backend = NativeBackend(self.root, trial=True)
        self.addCleanup(self.backend.close)

    def test_catalogue_and_disabled_trial_never_activate(self):
        from kompas_mcp24.native import NativeBackend
        offline = NativeBackend(self.root)
        caps = offline.capabilities()
        self.assertEqual(caps["circle"]["status"], "documented")
        self.assertNotIn("api", caps["hatch"]["readers"]["islands"])
        with self.assertRaises(CadError) as ctx:
            offline.open_document("fresh.cdw", True, {})
        self.assertEqual(ctx.exception.code, "trial_required")
        offline.close()
        self.start.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def open(self):
        return self.backend.open_document("sample.cdw", True, {})

    def test_sheet_change_on_dispatch_is_caught_before_native_add(self):
        flow = Workflow(self.root / "journal", self.backend)
        key = flow.document("create", "sheet.cdw")["document_id"]
        payload = {"sheet":1, "view":"main", "frame":"view_mm", "operations":[
            {"id":"edge", "op":"circle", "center":[1,2], "radius":3}]}
        plan = flow.plan(key, payload)
        real_create = self.backend.create
        def after_preflight(*args):
            self.port.ActiveDocument.LayoutSheets.append(Obj())
            return real_create(*args)
        with patch.object(self.backend, "create", side_effect=after_preflight):
            result = flow.apply(key, plan["plan_id"], plan["revision"], "late-sheet")
        self.assertNotEqual(result["status"], "verified")
        self.assertEqual(self.port.ActiveDocument.view.Circles.Count, 0)

    def test_leader_to_a_closed_spline_can_be_built_then_read_in_the_panel(self):
        flow = Workflow(self.root / "journal", self.backend)
        key = flow.document("create", "leader.cdw")["document_id"]
        plan = flow.plan(key, {"view":"main", "frame":"view_mm", "operations":[
            {"id":"part","op":"spline","points":[[0,0],[2,0],[1,2],[0,0]]},
            {"id":"pos","op":"position_leader","target":"part","tip":[1,.4],"shelf":[5,5],"text":"1"}]})
        pending = flow.apply(key, plan["plan_id"], plan["revision"], "leader-spline")
        self.assertEqual(pending["status"], "ui_required", pending["operations"][-1])
        step = pending["step"]
        self.assertEqual((step["operation"],step["action"]), ("pos","inspect"))
        view = self.port.ActiveDocument.view
        self.assertEqual((view.NurbsesByPoints.Count,view.Leaders.Count), (1,1))
        receipt = {k:step[k] for k in ("document_id","instance","view","object_ref","revision")}
        receipt.update(phase="post_selection", observations=[
            {"property":k,"channel":"ui_properties","reselected":True,"field":k,"observed":v,"evidence_ref":k}
            for k,v in (("target",str(view.NurbsesByPoints[0].Reference)),("tip_in_target",True))])
        self.assertEqual(flow.resume(step["token"],receipt)["status"], "verified")

    def test_unexpected_version_is_rejected_before_opening_a_document(self):
        self.port.Version = (True, 25, 1, 0, 3)
        with self.assertRaises(CadError) as ctx:
            self.open()
        self.assertEqual(ctx.exception.code, "wrong_version")
        self.assertEqual(self.port.Documents.Count, 0)
        self.assertEqual(self.port.startup_error.code, "wrong_version")

    def test_version_accepts_marshaled_result_out_parameter_in_declared_order(self):
        self.port.Version = (24, 1, 2, 321, True)
        self.assertEqual(self.open()["version"], [24, 1, 2, 321])

    def test_logical_frames_are_metadata_and_do_not_create_extra_cad_views(self):
        frames = {"wire":{"native_view":"main","origin":[2, 6]}}
        desc = self.backend.open_document("new.cdw", True, {"logical_views":frames})
        self.assertEqual(desc["logical_views"], frames)
        self.assertEqual(set(desc["views"]), {"main"})
        frames["wire"]["origin"][0] = 100.
        self.assertEqual(desc["logical_views"]["wire"]["origin"], [2, 6])

    def test_open_copies_source_and_checkpoint_never_replaces_an_existing_file(self):
        source = self.root / "original.cdw"
        source.write_bytes(b"source fixture")
        doc = self.backend.open_document(str(source), False, {})
        self.assertNotEqual(source, Path(doc["path"]))
        self.assertEqual(Path(doc["path"]).read_bytes(), b"source fixture")
        destination = self.root / "out.cdw"
        destination.write_bytes(b"prior copy")
        with self.assertRaises(CadError):
            self.backend.checkpoint(doc, str(destination))
        self.assertEqual(destination.read_bytes(), b"prior copy")
        copied = self.root / "saved.cdw"
        self.backend.checkpoint(doc, str(copied))
        self.assertEqual(copied.read_bytes(), b"fake-private-geometry")
        self.assertEqual(self.port.ActiveDocument.PathName, doc["path"])
        self.assertEqual(source.read_bytes(), b"source fixture")
        self.backend.close()
        self.assertEqual(len(set(self.port.threads)), 1)
        self.assertNotEqual(self.port.threads[0], threading.get_ident())

    def test_readback_tracks_actual_geometry_and_the_observed_arc_branch(self):
        doc = self.open()
        for kind, params in (("line", {"start":[1, 2], "end":[5, 6]}),
                             ("circle", {"center":[4, 4], "radius":2.25, "style":"Осевая"}),
                             ("arc", {"start":[1, 0], "through":[0, 1], "end":[-1, 0]})):
            self.backend.create(doc, {"op":kind, "view":"main", "params":params}, {})
        view = self.port.ActiveDocument.view
        self.assertEqual((view.Arcs[0].X3, view.Arcs[0].Y3), (0, 1))
        view.Arcs[0].Xc, view.Arcs[0].Yc = 0, 0
        view.Arcs[0].Radius, view.Arcs[0].Direction = 1, True
        view.Circles[0].Radius = 8
        snap = self.backend.snapshot(doc)
        objects = {r["properties"]["native_type"]:r["properties"] for r in snap["objects"].values()}
        self.assertTrue(snap["complete"], snap["warnings"])
        self.assertEqual(objects["circle"]["radius"], 8)
        self.assertEqual(objects["circle"]["style"], "Осевая")
        self.assertEqual(objects["line"]["end"], [5, 6])
        self.assertEqual(objects["arc"]["through"], {"start":[1, 0], "end":[-1, 0], "center":[0, 0], "radius":1, "ccw":False})

    def test_explicit_hatch_cast_and_incomplete_collection_are_visible(self):
        doc = self.open()
        view = self.port.ActiveDocument.view
        native_hatch = view.Hatches.Add()
        native_hatch.HatchAngle, native_hatch.Step = 45., 1.25
        native_hatch.Style, native_hatch.IsSheetAngle = 0, True
        native_hatch.Update()
        snap = self.backend.snapshot(doc)
        self.assertIn("IHatch", self.port.interfaces)
        props = snap["objects"][str(native_hatch.Reference)]["properties"]
        self.assertEqual(props["angle_deg"], 45.)
        self.assertEqual(props["spacing_mm"], 1.25)
        self.assertNotIn("islands", props)
        view.inventory_error = True
        snap = self.backend.snapshot(doc)
        self.assertFalse(snap["complete"])
        self.assertTrue(snap["warnings"])
        del view.Hatches
        snap = self.backend.snapshot(doc)
        self.assertTrue(any(w.get("collection") == "Hatches" for w in snap["warnings"]))

    def test_center_and_linear_dimension_are_independent_associative_objects(self):
        doc = self.open()
        circle = self.backend.create(doc, {"op":"circle","view":"main","params":{"center":[1, 4],"radius":2}}, {})
        center = self.backend.create(doc, {"op":"center_mark","view":"main",
            "params":{"target":"wire","axes":["horizontal","vertical"],"center":[1, 4]}}, {"wire":circle})
        measure = self.backend.create(doc, {"op":"dimension","view":"main",
            "params":{"kind":"linear","start":[1, 4],"end":[4, 8],"position":[10, 12],"orientation":"aligned"}}, {})
        view = self.port.ActiveDocument.view
        view.LineDimensions[0].NominalValue = 5.
        snap = self.backend.snapshot(doc)
        self.assertEqual(snap["objects"][measure]["properties"]["nominal_value"], 5.)
        props = snap["objects"][center]["properties"]
        self.assertEqual(props["axes"], ["horizontal", "vertical"])
        self.assertEqual(props["target"], circle)
        self.assertTrue(props["native_center_mark_or_circle_axes"])
        view.CentreMarkers[0].Angle = 40.
        self.assertNotEqual(self.backend.snapshot(doc)["objects"][center]["properties"].get("axes"), ["horizontal","vertical"])

    def test_foreign_document_prevents_writes_and_stale_session_is_not_reused(self):
        doc = self.open()
        self.port.ActiveDocument = TestDocument(str(self.root / "different.cdw"))
        with self.assertRaises(CadError):
            self.backend.create(doc, {"op":"circle","view":"main","params":{"center":[1, 4],"radius":2}}, {})
        self.assertEqual(self.port.Documents[0].view.Circles.Count, 0)
        with self.assertRaises(CadError):
            self.backend.snapshot({**doc, "instance":"another process"})

    def test_capabilities_do_not_leak_mutable_state(self):
        first = self.backend.capabilities()
        first["circle"]["writers"].clear()
        self.assertIn("api", self.backend.capabilities()["circle"]["writers"])

    def test_bad_source_fails_before_trial_launch(self):
        for name in ("../other.cdw", "drawing.txt", "absent.cdw"):
            with self.subTest(name=name), self.assertRaises(CadError):
                self.backend.open_document(name, False, {})
        self.start.assert_not_called()

    def test_unknown_objects_are_listed_even_outside_named_collections(self):
        doc = self.open()
        view = self.port.ActiveDocument.view
        view.foreign.append(Obj(DrawingObjectType=45, Reference=721, LayerNumber=9, Style=1))
        snapshot = self.backend.snapshot(doc)
        self.assertEqual(snapshot["objects"]["721"]["properties"]["native_type"], "drawing_type_45")
        self.assertTrue(any(w.get("object_ref") == "721" for w in snapshot["warnings"]))
        self.assertFalse(snapshot["scope_complete"])

    def test_spline_observed_interpolation_and_edited_position_leader_tip(self):
        doc = self.open()
        curve = self.backend.create(doc, {"op":"spline","view":"main","params":{
            "points":[[1, 3], [0, 4], [2, 6]], "style":"Для линии обрыва"}}, {})
        ref = self.backend.create(doc, {"op":"position_leader","view":"main","params":{
            "tip":[0, 1], "shelf":[4, 7], "text":"18"}}, {})
        view = self.port.ActiveDocument.view
        view.Leaders[0].SetBranchX(0, 9.)
        snap = self.backend.snapshot(doc)["objects"]
        self.assertEqual(snap[curve]["properties"]["points"], [[1., 3.], [0., 4.], [2., 6.]])
        self.assertEqual(snap[curve]["properties"]["style"], "Для линии обрыва")
        self.assertEqual(snap[ref]["properties"]["tip"], [9., 1.])
        self.assertEqual(snap[ref]["properties"]["shelf"], [4., 7.])
        self.assertEqual(snap[ref]["properties"]["text"], "18")

    def test_radial_dimension_selects_existing_support_and_preserves_measured_nominal(self):
        doc = self.open()
        host = self.backend.create(doc, {"op":"circle","view":"main",
            "params":{"center":[1, 2], "radius":3.}}, {})
        ref = self.backend.create(doc, {"op":"dimension","view":"main","params":{
            "kind":"radial","target":"circle","center":[1, 2],"radius":3.,"position":[8, 5]}}, {"circle":host})
        dim = self.port.ActiveDocument.view.RadialDimensions[0]
        dim.Xc, dim.Yc, dim.Radius = dim.BaseObject.Xc, dim.BaseObject.Yc, dim.BaseObject.Radius
        dim.NominalValue = 2.99
        values = self.backend.snapshot(doc)["objects"][ref]["properties"]
        self.assertEqual(values["target"], host)
        self.assertEqual(values["kind"], "radial")
        self.assertEqual(values["position"], [8., 5.])
        self.assertEqual(values["nominal_value"], 2.99)

    def test_failed_typed_hatch_cast_is_partial_and_cannot_certify_an_empty_collection(self):
        doc = self.open()
        view = self.port.ActiveDocument.view
        view.Hatches.Add().Update()
        cast = self.port.cast
        def broken_cast(obj, interface):
            if interface == "IHatch":
                raise ValueError("typed interface missing")
            return cast(obj, interface)
        self.port.cast = broken_cast
        snapshot = self.backend.snapshot(doc)
        self.assertEqual(snapshot["collections"]["main"]["Hatches"]["status"], "partial")
        self.assertTrue(snapshot["complete"])  # Its reference was present in both inventories.
        self.assertFalse(snapshot["scope_complete"])
        self.assertEqual(snapshot["unobserved_refs"], [str(view.Hatches[0].Reference)])

    def test_physical_region_crops_the_returned_native_raster_in_sheet_coordinates(self):
        from PIL import Image
        doc = self.open()
        native = self.port.ActiveDocument
        native.view.X, native.view.Y, native.view.Scale, native.view.Angle = 7., 10., 2., 90.
        native.LayoutSheets = Collection([Obj(Format=Obj(FormatWidth=25.4, FormatHeight=25.4))])

        params = Obj()
        native.GetDocumentGabarit = lambda: (True, 0., 0., 25.4, 25.4)
        native.GetInterface = lambda kind: params if kind == 10130 else None
        # v24 returns one extra millimetre of raster width and height, with the sheet centered.
        params.CalcRasterGabarits = lambda held: (held is native, 25.4, 25.4, 624., 624.)

        def export(path, settings):
            self.assertEqual(path, "")
            self.assertIs(settings, params)
            self.assertTrue(settings.ReturnResultAsArrayBytes)
            self.assertEqual((settings.RasterFormat, settings.Resolution, settings.Scale), (3, 600, 1.))
            raster = Image.new("RGB", (624, 624), "white")
            # The fiducial at sheet (6, 11) includes the measured 12-pixel raster margins.
            raster.putpixel((154, 352), (220, 35, 0))
            encoded = io.BytesIO()
            raster.save(encoded, format="PNG")
            settings.ResultArrayBytes = memoryview(encoded.getvalue())
            return True

        native.SaveAsToRasterFormat = export
        result = self.backend.render_region(doc, {"view":"main","bounds":[0, 0, 1, 1]})
        self.assertEqual(result["source"], "kompas_native_raster")
        self.assertEqual(result["sheet_bounds_mm"], [5., 10., 7., 12.])
        self.assertEqual(result["source_pixel_bounds"], [130, 328, 178, 376])
        with Image.open(io.BytesIO(base64.b64decode(result["data"]))) as crop:
            self.assertIn((220, 35, 0), {pixel for _, pixel in crop.getcolors()})
        params.CalcRasterGabarits = lambda held: (True, 25.4, 25.4, 618., 618.)
        with self.assertRaises(CadError) as mismatch:
            self.backend.render_region(doc, {"view":"main", "bounds":[0, 0, 1, 1]})
        self.assertEqual(mismatch.exception.code, "preview_unavailable")
        native.LayoutSheets.append(native.LayoutSheets[0])
        with self.assertRaises(CadError):
            self.backend.render_region(doc, {"view":"main","bounds":[0, 0, 1, 1]})
