import unittest
import os
import io
from types import SimpleNamespace
from unittest.mock import patch

from kompas_mcp24 import native_drawing, tool_registry
from kompas_mcp24.background_commands import panel_aliases
from kompas_mcp24.command_catalog import discover_archives
from kompas_mcp24.command_guide import CommandGuide
from kompas_mcp24.evidence import _assess, _difference
from kompas_mcp24.legacy_help import find_extractor
from kompas_mcp24.native_layout import blank_sheet_definition
from kompas_mcp24 import native_preview


class Topics:
    def query(self, action, query, tool_id, section, offset, limit, *, kind):
        rows = [{"tool_id": "kompas_ru-ru:cm_remote_element.html", "title": "Выносной элемент", "kind": "command"},
                {"tool_id": "kompas_ru-ru:cm_create_main_remote_view.html", "title": "Выносной элемент", "kind": "command"},
                {"tool_id": "other:cm_remote_element.html", "title": "Выносной элемент", "kind": "article"}]
        return next(row for row in rows if row["tool_id"] == tool_id) if action == "describe" else {"items": rows}


class GuideTests(unittest.TestCase):
    def setUp(self):
        flow = SimpleNamespace(backend=SimpleNamespace(mode="shared"), _capabilities=native_drawing.capabilities)
        self.guide = CommandGuide(flow)
        self.guide.catalog = Topics()

    def test_same_title_separate_command_and_namespace(self):
        result = self.guide.query("search", "Выносной элемент")
        first, second, article = [v["execution"] for v in result["items"]]
        self.assertEqual([entry["route"] for entry in first], ["typed", "assisted_ui"])
        self.assertEqual(first[0]["operation"], "remote_element")
        self.assertEqual([entry["route"] for entry in second], ["assisted_ui"])
        self.assertEqual(article[0]["route"], "documentation")
        self.assertEqual(result["typed_matches"][0]["tool_id"], "remote_element")

    def test_input_only_and_computed_fields_of_a_designation(self):
        card = self.guide.query("describe", tool_id="remote_element")["execution"][0]
        self.assertIn("through", card["parameters"])
        self.assertNotIn("through", card["readers"])
        self.assertEqual(card["readers"]["shelf_angle_deg"], ["api"])
        self.assertIs(card["ui_parameters"]["shelf_length"]["read_only"], True)
        self.assertEqual(card["edit"], "cad_edit")

    def test_background_claims_follow_the_specific_dimension_variant(self):
        from kompas_mcp24.command_guide import DIMENSION_KINDS
        for page, kind in DIMENSION_KINDS.items():
            key = "kompas_ru-ru:" + page
            entry = self.guide._attach({"tool_id": key, "kind": "command"}, {key: ["dimension"]})["execution"][0]
            self.assertEqual(entry["parameter_defaults"], {"kind": kind})
            self.assertEqual(entry["background_available"], kind != "diametral")
            self.assertEqual("edit" in entry, kind == "linear")
            if kind == "linear":
                self.assertEqual(set(entry["edit_fields"]), {"arrow_type1", "arrow_type2", "dimension_label"})

    def test_native_search_and_aliases_follow_executable_fields(self):
        for query, operation in (("line", "line"), ("Сплайн по точкам", "spline"), ("Размещение текста", "drawing_text"),
                                 ("Дуга по трём точкам", "arc"), ("Положение рамки", "datum_base")):
            with self.subTest(query=query):
                result = self.guide.query("search", query, section="mcp", limit=1)
                self.assertEqual(result["items"][0]["tool_id"], operation)
        for operation in self.guide.operations:
            route = self.guide.query("describe", tool_id=operation)["execution"][0]
            for label, alias in panel_aliases(operation).items():
                with self.subTest(operation=operation, label=label):
                    if not alias.get("input_only"):
                        self.assertIn(alias["parameter"], route["parameters"])
        self.assertEqual(self.guide.query("describe", tool_id="circle")["execution"][0]["edit_fields"], ["style"])

    def test_one_capability_read_per_list_and_no_window_offered_in_private_session(self):
        flow = self.guide.workflow
        with patch.object(flow, "_capabilities", wraps=flow._capabilities) as calls:
            self.guide.query("list", section="mcp", limit=50)
            calls.assert_called_once()
            flow.backend.private = True
            api, ui = self.guide.query("search", "Выносной элемент")["items"][0]["execution"]
            self.assertEqual(calls.call_count, 2)
            self.assertTrue(api["background_available"])
            self.assertFalse(ui["available"])
            flow.backend.private = False
            self.assertTrue(self.guide.query("search", "Выносной элемент")["items"][0]["execution"][1]["available"])

    @unittest.skipUnless(discover_archives(), "No installed v24 help archive")
    def test_2d_routes_precede_homonyms_but_do_not_attach_to_other_commands(self):
        guide = CommandGuide(self.guide.workflow, archives=discover_archives()[:1])
        for query, operation in (("База", "datum_base"), ("Линейный размер", "dimension"),
                                 ("Линия-выноска", "leader"), ("Дуга по трём точкам", "arc"),
                                 ("Сплайн по точкам", "spline"), ("Окружность по трем точкам", "circle"),
                                 ("Прямоугольник", "rectangle"), ("Линия сложного разреза/сечения", "cut_line")):
            with self.subTest(query=query):
                first = guide.query("search", query, kind="command", limit=1)["items"][0]
                self.assertEqual(first["execution"][0].get("operation"), operation, first["tool_id"])
        for tool in ("cm_base_3d.html", "1432_okruznosti.html#okr_kasateln_krivoy"):
            card = guide.query("describe", tool_id="kompas_ru-ru:" + tool)
            self.assertNotIn("typed", [r["route"] for r in card["execution"]])

    def test_blank_drawing_settings_do_not_bind_a_new_view_to_a_source_ref(self):
        views = {"main": {"native_view": 0, "origin": [0, 0], "angle_deg": 0., "scale": 1},
                 "enlarged": {"native_view": 7, "native_name": "Вид 1", "origin": [65, 81],
                              "angle_deg": 30, "scale": 2}}
        layout = {"format": 3, "vertical": False, "stamp_cells": {"2": "Образец"}}
        data = blank_sheet_definition({"sheets": [{"layout": layout}], "views": views})
        self.assertEqual(data["blank_metadata"]["views"]["Вид 1"],
                         {"origin": [65, 81], "angle_deg": 30, "scale": 2})
        self.assertEqual(data["blank_view_names"]["enlarged"], "Вид 1")
        self.assertEqual(data["blank_metadata"]["views"]["main"]["native_view"], 0)
        self.assertEqual(data["blank_metadata"]["layout"], layout)

    def test_native_quality_preserves_the_export_pixel_grid_for_the_entire_sheet(self):
        from PIL import Image
        fmt = SimpleNamespace(FormatWidth=85., FormatHeight=65.)
        sheets = SimpleNamespace(Count=1, Item=lambda index: SimpleNamespace(Format=fmt))
        doc = SimpleNamespace(LayoutSheets=sheets)
        size = (round(85 * 600 / 25.4), round(65 * 600 / 25.4))
        img = io.BytesIO()
        Image.new("RGB", size, "white").save(img, "PNG")
        view = {"origin": [0, 0], "scale": 1, "angle_deg": 0}
        bounds = {"view": "main", "bounds": [0, 0, 85, 65]}
        export = (img.getvalue(), (0, 0, 85, 65), size)
        with patch.object(native_preview, "export_api7", return_value=export):
            preview = native_preview.render(None, doc, view, bounds)
            full = native_preview.render(None, doc, view, {**bounds, "quality": "native"})
        self.assertTrue(preview["downsampled"])
        self.assertFalse(full["downsampled"])
        self.assertEqual(full["output_size_px"], list(size))

    def test_borderless_native_content_is_opt_in_and_cannot_report_sheet_coordinates(self):
        import base64
        from PIL import Image
        from kompas_mcp24.common import CadError
        from kompas_mcp24.workflow_observations import normalize_region
        sheets = SimpleNamespace(Count=1, Item=lambda _: SimpleNamespace(Format=SimpleNamespace(FormatWidth=594, FormatHeight=841)))
        view = {"origin":[0,0], "scale":1, "angle_deg":0}
        strict = {"view":"main", "bounds":[0,0,594,841], "quality":"native"}
        region = normalize_region({**strict,"fallback":"document_content"}, {"main":view})
        png = io.BytesIO()
        Image.new("RGB",(150,400),"white").save(png,"PNG")
        export = (png.getvalue(), (0,0,594,841), (4124,5835))
        with patch.object(native_preview, "export_api7", return_value=export):
            with self.assertRaises(CadError):
                native_preview.render(None, SimpleNamespace(LayoutSheets=sheets), view, strict)
            actual = native_preview.render(None, SimpleNamespace(LayoutSheets=sheets), view, region)
        self.assertEqual(actual["registration"],"unavailable")
        self.assertEqual(actual["output_size_px"],[150,400])
        self.assertNotIn("sheet_bounds_mm",actual)
        self.assertEqual(base64.b64decode(actual["data"]), png.getvalue())

    @unittest.skipUnless(os.name == "nt", "Windows stdio environment")
    def test_minimal_stdio_environment_keeps_installed_chm_reader(self):
        extractor = find_extractor()
        if extractor is None:
            self.skipTest("No supported CHM extractor installed")
        clean = {k: v for k, v in os.environ.items() if k.casefold() not in
                 ("programfiles", "programw6432", "programfiles(x86)")}
        with patch.dict(os.environ, clean, clear=True):
            self.assertIsNotNone(find_extractor())

    def test_all_operations_have_an_example_and_a_runnable_public_spelling(self):
        page = self.guide.query("list", section="mcp", limit=50)
        self.assertEqual(page["total"], len(page["items"]))
        for item in page["items"]:
            with self.subTest(item=item["tool_id"]):
                operation = item["tool_id"]
                card = self.guide.query("describe", tool_id=operation)["execution"][0]
                self.assertEqual(card["example"]["op"], operation)
                self.assertTrue(card["parameters"])
        self.assertEqual({v[0].__name__.split(".")[-1] for v in tool_registry.operations().values()},
                         set(tool_registry.PROVIDERS))

    def test_rotated_text_is_directional_and_nested_geometry_has_a_tolerance(self):
        self.assertEqual(_difference("angle_deg", 5, 185, "drawing_text"), 180)
        self.assertEqual(_difference("angle_deg", 5, 185, "hatch"), 0)
        self.assertAlmostEqual(_difference("branches", [[[1, 2]]], [[[1, 2.0005]]], "leader"), .0005)
        self.assertEqual(_difference("semi_axis_lengths", [3, 4, 5, 6], [3, 4, 5, 6.125], "center_mark"), .125)
        evidence = {"channel": "api", "evidence_ref": "api/reopened/7", "observed": [10, 20], "units": "deg"}
        grade, _ = _assess("shelf_start", [10, 20], evidence, .001, ["api"], "remote_element")
        self.assertEqual(grade, "partial")
