import unittest
from types import SimpleNamespace

from kompas_mcp24 import native_drawing, tool_registry
from kompas_mcp24.command_guide import CommandGuide
from kompas_mcp24.background_commands import _parameters
from kompas_mcp24.common import CadError
from kompas_mcp24.detail_geometry import read_dimension_heads, write_dimension_heads
from kompas_mcp24.edit_workflow import _prepare
from kompas_mcp24.geometry import dimension_line_offset
from kompas_mcp24.planning import compile_plan
from kompas_mcp24.workflow_observations import annotation_summary, check_annotations


class AnnotationDraftingTests(unittest.TestCase):
    def operation(self, op, **params):
        doc = {"views": {"main": {"origin":[0,0], "scale":1, "angle_deg":0}}}
        payload = {"view":"main", "frame":"view_mm", "operations":[{"id":"test", "op":op, **params}]}
        return compile_plan(payload, doc, native_drawing.capabilities())["operations"][0]

    def test_auto_linear_checks_the_dimension_line_and_manual_checks_the_text_anchor(self):
        params = dict(kind="linear", start=[10,20], end=[13,24], position=[6,23], orientation="aligned")
        auto = self.operation("dimension", **params, arrow_type1="arrow", arrow_type2="notch",
                              dimension_layout={"text_placement":"automatic"})
        self.assertAlmostEqual(auto["expected"]["line_offset_mm"], 5.)
        self.assertNotIn("position", auto["required"])
        self.assertIn("arrow_type2", auto["required"])
        manual = self.operation("dimension", **params, dimension_layout={"text_placement":"manual"})
        self.assertIn("position", manual["required"])
        for value in ("triangle_90", 2, None):
            with self.assertRaises(CadError):
                self.operation("dimension", **params, arrow_type2=value)

    def test_new_label_and_explicit_style(self):
        label = dict(position=[1,2], text="Ось")
        default = self.operation("drawing_text", **label)["expected"]
        self.assertEqual((default["font_name"], default["italic"]), ("GOST type AU", True))
        custom = self.operation("drawing_text", **label, font_name="Times New Roman", italic=False)["expected"]
        self.assertEqual((custom["font_name"], custom["italic"]), ("Times New Roman", False))
        styled = self.operation("drawing_text", **label, text_style=7)["expected"]
        self.assertNotIn("font_name", styled)

    def test_text_replacement_reapplies_the_measured_font_to_new_sdk_components(self):
        key = "drawing_text"
        font = dict(font_name="GOST type AU",font_height_mm=3.2,italic=True,bold=False,
                    underline=False,width_factor=1.,font_color=0)
        p = {"native_type":key,"is_text_mark":False,"position":[1,2],"text":"−15",
             "text_runs":[[dict(font,text="−15")]], **font}
        views = {"main":{"origin":[0,0],"scale":1,"angle_deg":0}}
        state = {"snapshot":{"complete":True,"objects":{"42":{"view":"main","properties":p}}},"descriptor":{"views":views}}
        def prepare(patch):
            return _prepare(state,"42",key,patch,native_drawing.capabilities()[key],tool_registry.operations()[key])["op"]["params"]
        self.assertEqual(prepare({"text":"-15"}), {"text":"-15", **font})
        self.assertEqual(prepare({"position":[2,3]}), {"position":[2,3]})
        p["text_runs"][0].append(dict(font,text="X",italic=False))
        p.pop("italic")
        with self.assertRaises(CadError):
            prepare({"text":"new"})
        self.assertIs(prepare({"text":"new","italic":False})["italic"], False)

    def test_native_search_and_head_schemas(self):
        flow = SimpleNamespace(backend=SimpleNamespace(mode="shared"), _capabilities=native_drawing.capabilities)
        guide = CommandGuide(flow)
        for query, wanted in (("линейный размер","dimension"), ("стрелка оси","leader"), ("шрифт ГОСТ","drawing_text")):
            rows = guide.query("search", section="mcp", query=query)["items"]
            self.assertIn(wanted, [row["tool_id"] for row in rows])
        for op in ("dimension", "angular_dimension"):
            schema = guide.query("describe", tool_id=op)["execution"][0]["parameters"]["arrow_type1"]
            self.assertIn("notch", schema["enum"])
            self.assertNotIn("triangle_60", schema["enum"])

    def test_numeric_offset_ignores_travel_along_line_but_detects_its_wrong_side(self):
        for orientation, end, position, slide, offset in (
            ("horizontal", [5,4], [2,3], [9,3], 3),
            ("vertical", [5,4], [2,3], [2,9], 2),
            ("aligned", [3,4], [-4,3], [2,11], 5),
        ):
            for measured in (position, slide):
                self.assertAlmostEqual(dimension_line_offset([0,0], end, measured, orientation), offset)
            self.assertAlmostEqual(dimension_line_offset([0,0], end, [-v for v in position], orientation), -offset)

    def test_arrow_types_are_independent_native_properties(self):
        opts = SimpleNamespace(ArrowType1=2, ArrowType2=9)
        patch = _parameters("angular_dimension", {"Первая стрелка":"Засечка"}, {})
        write_dimension_heads(opts, patch)
        self.assertEqual((opts.ArrowType1, opts.ArrowType2), (5,9))
        observed = {}
        read_dimension_heads(lambda: opts, lambda key, read: observed.update({key: read()}))
        self.assertEqual(observed, {"arrow_type1":"notch", "arrow_type2":"open"})
        with self.assertRaises(CadError):
            _parameters("angular_dimension", {"arrow_type1":"none", "Первая стрелка":"Засечка"}, {})

    def test_inventory_counts_objects_and_reports_missing_and_mixed_text(self):
        props = [
            {"native_type":"line"}, {"native_type":"drawing_text","text":"120","font_name":"Times New Roman","italic":True},
            {"native_type":"dimension","kind":"linear"}, {"native_type":"angular_dimension"},
            {"native_type":"leader", "arrow_type":"arrow", "shelf_direction":"none","branches":[[[0,0]]]},
            {"native_type":"leader", "arrow_type":"none", "shelf_direction":"none","branches":[[[0,0]]]},
            {"native_type":"drawing_text","text_runs":[[{"font_name":"Example","italic":False}]*2,
                                                     [{"font_name":"GOST type AU","italic":True}]]},
            {"native_type":"drawing_text"}
        ]
        result = annotation_summary({str(i):{"properties":p} for i,p in enumerate(props)})
        self.assertEqual(result["dimensions"], {"linear":1,"angular":1})
        self.assertEqual(result["shelfless_arrow_leaders"], 1)
        self.assertEqual(result["drawing_texts"], 3)
        self.assertEqual(result["fonts_unobserved"], 1)
        self.assertEqual(sorted(row["objects"] for row in result["text_fonts"]), [1,1,1])

    def test_brief_rejects_imitation_and_cannot_pass_on_incomplete_inventory(self):
        font = {"font_name":"GOST type AU","italic":True}
        expect = {"dimensions":{"linear":1},"shelfless_arrow_leaders":1,"text_font":font}
        actual = annotation_summary({"1":{"properties":{"native_type":"line"}},
                                     "2":{"properties":{"native_type":"drawing_text","text":"120",
                                                        "font_name":"Times New Roman","italic":True}}})
        check = check_annotations(actual, expect, True)
        self.assertEqual(check["status"], "mismatch")
        self.assertEqual(set(check["differences"]), {"dimensions.linear","shelfless_arrow_leaders","text_font"})
        self.assertEqual(check_annotations(actual, {"dimensions":{"linear":1}}, False)["status"], "partial")
        self.assertEqual(check_annotations(actual, {"dimensions":{"linear":0}}, True)["status"], "verified")
        self.assertEqual(check_annotations(actual, {"drawing_texts":0}, False)["status"], "mismatch")
        with self.assertRaises(CadError):
            check_annotations(actual, {"dimensions":{"linear":True}}, True)
