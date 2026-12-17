"""Independently observe the dimension geometry and the editable API7 dimension text."""
import math
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from kompas_mcp24 import native_drawing as drawing
from kompas_mcp24.common import CadError
from kompas_mcp24.planning import compile_plan
from kompas_mcp24.simulator import SimulatorBackend
from test_native import Entity, TestPort, TestView


DATA = {"mode":"kompas","sheets":[{"number":1,"name":"Лист 1"}],
        "views":{"main":{"origin":[0,0],"scale":1,"angle_deg":0}}}


def plan(label, *, length=50, capabilities=None):
    row = {"id":"thread","op":"dimension","kind":"linear","orientation":"horizontal",
           "start":[0,0],"end":[length,0],"position":[2,6],"dimension_label":label}
    return compile_plan({"view":"main","frame":"view_mm","operations":[row]}, DATA,
                        drawing.capabilities() if capabilities is None else capabilities,
                        {"writers":["api"],"readers":["api"]})["operations"][0]


class Dimension(Entity):
    def __init__(self, collection):
        super().__init__(collection, 9, 337)
        self.Prefix, self.Suffix = SimpleNamespace(Str=""), SimpleNamespace(Str="")
        self.NominalText, self.TextUnder = SimpleNamespace(Str=""), SimpleNamespace(Str="")
        self.Sign, self.SignFont, self.AutoNominalValue = 0, "Symbol type A", True

    @property
    def NominalValue(self):
        return math.dist((self.X1, self.Y1),(self.X2,self.Y2))


class DimensionLabelTests(unittest.TestCase):
    def native_result(self, label, length):
        view = TestView()
        view.LineDimensions.Add = lambda: Dimension(view.LineDimensions)
        port = TestPort()
        op = plan(label,length=length)
        ref = drawing.put_entity(port,view,op,{})
        rows, warnings, _, complete, _ = drawing.inventory(port,view,"main",read_only=True)
        self.assertTrue(complete,warnings)
        return view.LineDimensions[0],rows[ref]["properties"],op

    def test_automatic_thread_and_diameter_use_the_native_sign(self):
        for sign, suffix, length in ((4,"×1,5",12),(4,"×1",8),(1,"",24)):
            with self.subTest(sign=sign,length=length):
                obj, observed, op = self.native_result({"sign":sign,"suffix":suffix},length)
                self.assertEqual((obj.Sign,obj.Suffix.Str,obj.Prefix.Str,obj.AutoNominalValue),
                                 (sign,suffix,"",True))
                self.assertEqual(observed["dimension_label"],{"sign":sign,"prefix":"","suffix":suffix,
                                                           "text_under":"","auto_nominal":True})
                self.assertEqual(observed["nominal_value"],length)
                self.assertIn("dimension_label",op["required"])
                self.assertEqual(op["expected"]["dimension_label"],observed["dimension_label"])

    def test_manual_text_and_custom_sign_preserve_geometry_and_survive_round_trip(self):
        label = {"sign":112,"sign_font":"Symbol type A","prefix":"2 отв. ","suffix":"×2",
                 "auto_nominal":False,"nominal_text":"99,5","text_under":"нижняя строка\nещё одна"}
        obj, observed, _ = self.native_result(label,50)
        self.assertEqual(obj.NominalText.Str, "99,5")
        self.assertFalse(obj.AutoNominalValue)
        self.assertEqual(obj.TextUnder.Str.splitlines(),["нижняя строка","ещё одна"])
        self.assertEqual(observed["dimension_label"],label)
        self.assertEqual(observed["nominal_value"],50)
        _, copied, _ = self.native_result(observed["dimension_label"],50)
        self.assertEqual(copied,observed)

    def test_offline_stores_the_caption_and_independently_measures_the_geometry(self):
        with tempfile.TemporaryDirectory() as tmp:
            storage = Path(tmp)
            backend = SimulatorBackend(storage)
            doc = backend.open_document("a.cad24.json",True,{})
            label={"sign":1,"auto_nominal":False,"nominal_text":"8"}
            op = plan(label,capabilities=backend.capabilities())
            ref = backend.create(doc,op,{})
            other = SimulatorBackend(storage)
            saved = other.open_document(doc["path"],False,{})
            prop = other.snapshot(saved)["objects"][ref]["properties"]
            self.assertEqual(prop["dimension_label"]["nominal_text"],"8")
            self.assertEqual(prop["nominal_value"],50)

    def test_invalid_or_contradictory_text_never_reaches_the_writer(self):
        for label in ("M12×1,5", {"sign":True},{"sign":-1},{"sign":7},{"sign_font":"Symbol type A"},
                      {"nominal_text":"42","auto_nominal":True},{"auto_nominal":False},
                      {"prefix":"две\nстроки"},{"suffix":8},{"text_under":"нулевой\x00символ"},
                      {"unknown":1}):
            with self.subTest(label=label),self.assertRaises(CadError):
                plan(label)
