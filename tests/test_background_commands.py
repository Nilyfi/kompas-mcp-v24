import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from kompas_mcp24 import native_drawing, tool_registry
from kompas_mcp24.background_commands import BackgroundCommands, panel_aliases
from kompas_mcp24.command_guide import CommandGuide
from kompas_mcp24.common import CadError
from kompas_mcp24.workflow import Workflow
from test_edit_workflow import EditPort


PANEL = {"Центр контура": [10, 12], "Форма контура": "Окружность",
         "Параметр окружности": "Диаметр", "Диаметр": 8,
         "Точка начала полки": [21, 23], "Полка": "Вправо",
         "Текст": "А", "Автосортировка": "Выключена"}
CANONICAL = {"center": [10, 12], "form": "circle", "diameter": 8,
             "shelf_start": [21, 23], "shelf_direction": "right",
             "text": "А", "auto_sorted": False}


class BackgroundPort(EditPort):
    def capabilities(self):
        return native_drawing.capabilities()

    def prepare_ui(self, doc):
        raise AssertionError("Unexpected window handoff")

    def create(self, doc, op, bindings):
        self.create_count += 1
        ref = str(40 + self.create_count)
        properties = dict(op["expected"])
        if "target" in properties:
            properties["target"] = bindings[properties["target"]]
        self.docs[doc["path"]][ref] = {"view": op["view"], "properties": properties}
        return ref

    def edit_checked(self, doc, ref, op, bindings, expected_scope, guard):
        super().edit_checked(doc, ref, op, bindings, expected_scope, guard)
        self.docs[doc["path"]][ref]["properties"].update(op["expected"])
        return ref

    def render_region(self, doc, region):
        return {"status": "rendered", "source": "fixture_native_raster", "region": region}


class Catalog:
    def query(self, action, query, tool_id, section, offset, limit, *, kind):
        return {"tool_id": tool_id, "kind": "command", "title": tool_id,
                "source": {"url": "https://example.org/help"}}


class BackgroundCommandsTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.port = BackgroundPort(root)
        self.workflow = Workflow(root / "state", self.port)
        self.doc = self.workflow.document("create", root / "working.cdw")
        self.guide = CommandGuide(self.workflow)
        self.guide.catalog = Catalog()
        self.commands = BackgroundCommands(self.workflow, self.guide)

    def run_command(self, action, tool_id="remote_element", **changes):
        args = {"document_id": self.doc["document_id"], "view": "main", "parameters": PANEL}
        if action != "plan":
            args.update(expected_revision=self.doc["revision"], idempotency_key="command")
        return self.commands.run(action, tool_id, **{**args, **changes})

    def assert_error(self, code, fn):
        with self.assertRaises(CadError) as error:
            fn()
        self.assertEqual(error.exception.code, code)

    def test_plan_uses_panel_fields_without_changing_journal(self):
        before = self.workflow.journal.load(self.doc["document_id"])
        result = self.run_command("plan", "kompas_ru-ru:cm_remote_element.html")
        self.assertEqual(result["status"], "ready", result)
        self.assertEqual(result["plan"]["operations"][-1]["params"]["radius"], 4)
        self.assertEqual(result["parameters"], CANONICAL)
        self.assertEqual(result["frame"], "view_mm")
        self.assertEqual(self.workflow.journal.load(self.doc["document_id"]), before)
        self.assertEqual(panel_aliases("remote_element")["Полка"]["enum"]["Вправо"], "right")

    def test_polar_segment_and_equivalent_cartesian_request_share_one_write(self):
        parameters = {"Начальная точка": [10, 20], "Длина": 15, "Угол наклона": 90, "Стиль": "Тонкая"}
        made = self.run_command("create", "kompas_ru-ru:1418_postroenie_otrezkov_.html#otr_dve_tochki",
                                parameters=parameters)
        self.assertEqual(made["status"], "verified")
        self.assertEqual(made["properties"]["end"], [10, 35])
        replay = self.run_command("create", "line", parameters=made["parameters"])
        self.assertEqual(made["object_ref"], replay["object_ref"])
        self.assertEqual(self.port.create_count, 1)

    def test_circle_input_modes_preserve_command_anchor_and_normalize_radius(self):
        page = "kompas_ru-ru:1432_okruznosti.html#"
        for variant, parameters in (
                ("okr_po_centru_i_tochke", {"Центр": [5, 0], "Параметр окружности": "Диаметр", "Диаметр": 10}),
                ("okr_po_dvum_tochkam", {"Точки": [[0, 0], [10, 0]]}),
                ("okr_po_trem_tochkam", {"points": [[0, 0], [10, 0], [5, 5]]})):
            with self.subTest(variant=variant):
                result = self.run_command("plan", page + variant, parameters=parameters)
                self.assertEqual(result["status"], "ready")
                self.assertEqual(result["parameters"], {"center": [5, 0], "radius": 5})

    def test_ambiguous_or_invalid_constructions_fail_before_reading_the_drawing(self):
        page = "kompas_ru-ru:1432_okruznosti.html#"
        with patch.object(self.port, "snapshot", side_effect=AssertionError("Premature CAD call")):
            for operation, params in (
                    ("line", {"start": [1, 2], "length": 1}),
                    ("line", {"start": [1, 2], "length": -1, "angle_deg": 0}),
                    ("line", {"start": [1, 2], "end": [3, 4], "length": 1, "angle_deg": 0}),
                    ("line", {"start": [1, 2], "length": True, "angle_deg": 0}),
                    ("circle", {"Точки": [[0, 0], [4, 4], [8, 8]]}),
                    ("circle", {"Точки": [[0, 0], [0, 0]]}),
                    ("circle", {"Центр": [0, 0], "Радиус": 3, "Диаметр": 6}),
                    ("circle", {"Центр": [0, 0], "Радиус": 3, "Параметр окружности": "Диаметр"}),
                    (page + "okr_po_trem_tochkam", {"center": [0, 0], "radius": 2}),
                    (page + "okr_po_centru_i_tochke", {"points": [[1, 1], [3, 3]]}),
                    (page + "okr_po_dvum_tochkam", {"points": [[1, 1], [3, 3]], "radius": 3}),
                    ("kompas_ru-ru:liniya_razreza.html#mult_sec_line", {"Вершины": [[0, 0], [1, 1]]})):
                with self.subTest(params=params), self.assertRaises(CadError):
                    self.run_command("create", operation, parameters=params)
        self.assertEqual(self.port.create_count, 0)

    def test_text_datum_and_linear_dimension_panel_fields(self):
        for tool, params, expected in (
                ("cm_text.html", {"Надпись": "А", "Точка привязки": [1, 2], "Размещение текста": "Справа"},
                 {"text": "А", "position": [1, 2], "allocation": 0}),
                ("cm_base.html", {"Положение знака": [1, 2], "Положение рамки": [1, 10], "Текст": "Б"},
                 {"position": [1, 2], "label_position": [1, 10], "text": "Б"}),
                ("cm_diml.html", {"Первая точка привязки": [0, 0], "Вторая точка привязки": [10, 0],
                                  "Тип": "Горизонтальный", "Положение размерной линии": [5, 7]},
                 {"start": [0, 0], "end": [10, 0], "position": [5, 7], "kind": "linear", "orientation": "horizontal"}),
                ("liniya_razreza.html#mult_sec_line", {"Вершины": [[0, 0], [10, 0], [10, 10]], "Текст": "А"},
                 {"points": [[0, 0], [10, 0], [10, 10]], "text": "А"})):
            with self.subTest(tool=tool):
                result = self.run_command("plan", "kompas_ru-ru:" + tool, parameters=params)
                self.assertEqual(result["status"], "ready", result)
                self.assertEqual(result["parameters"], expected)

    def test_preview_stored_once_and_apply_still_reads_before_and_after(self):
        reads = []
        snapshot = self.port.snapshot

        def capture(doc):
            reads.append(self.port.create_count)
            return snapshot(doc)

        with patch.object(self.port, "snapshot", side_effect=capture), \
                patch("kompas_mcp24.workflow.compile_plan", side_effect=AssertionError("Plan compiled twice")):
            made = self.run_command("create")
        self.assertEqual(made["status"], "verified")
        self.assertGreaterEqual(reads.count(0), 2)
        self.assertEqual(reads[-1], 1)
        self.assertLessEqual(len(reads), 5)

    def test_foreign_change_after_plan_is_observed_before_write(self):
        store = self.workflow._store_plan

        def mutate(*args, **kwargs):
            result = store(*args, **kwargs)
            self.port.docs[self.doc["path"]]["99"] = {"view": "main", "properties": {"native_type": "line"}}
            return result

        with patch.object(self.workflow, "_store_plan", side_effect=mutate):
            self.assert_error("stale_revision", lambda: self.run_command("create"))
        self.assertEqual(self.port.create_count, 0)

    def test_create_replays_with_original_revision_and_native_reference(self):
        result = self.run_command("create", object_id="detail")
        self.assertEqual((result["status"], result["object_ref"]), ("verified", "41"), result)
        self.assertEqual(result["properties"]["radius"], 4)
        self.assertNotEqual(result["revision"], self.doc["revision"])
        with patch.object(self.workflow, "plan", side_effect=AssertionError("Replay replanned")):
            repeated = self.run_command("create", "kompas_ru-ru:cm_remote_element.html",
                                        object_id="detail", parameters=CANONICAL)
            self.assertEqual(repeated["object_ref"], result["object_ref"])
            self.assertEqual(repeated["plan"]["plan_id"], result["plan"]["plan_id"])
        self.assertEqual(self.port.create_count, 1)
        self.assert_error("idempotency_conflict", lambda: self.run_command(
            "create", object_id="detail", parameters={**CANONICAL, "diameter": 12}))

    def test_replay_recovers_interrupted_write_without_duplicating_object(self):
        create = self.port.create

        def interrupted(*args):
            create(*args)
            raise KeyboardInterrupt

        with patch.object(self.port, "create", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.run_command("create")
        result = self.run_command("create")
        self.assertEqual((result["status"], result["object_ref"]), ("verified", "41"))
        self.assertTrue(result["result"]["operations"][0]["recovered"])
        self.assertEqual(self.port.create_count, 1)

    def test_background_create_preserves_native_raster_permission(self):
        region = {"view": "main", "bounds": [0, 0, 40, 40], "quality": "native"}
        result = self.run_command("create")
        raster = self.workflow.inspect(self.doc["document_id"], region=region)["preview"]
        self.assertEqual(raster["source"], "fixture_native_raster")
        self.assertEqual(raster["revision"], result["revision"])
        state = self.workflow.journal.load(self.doc["document_id"])
        self.assertEqual(self.workflow._current_policy(state), {"writers": ["api"], "readers": ["api", "image"]})

        path = Path(self.doc["path"]).with_name("no-raster.cdw")
        limited = self.workflow.document("create", path, metadata={"policy": {"readers": ["api"]}})
        scope = dict(document_id=limited["document_id"], expected_revision=limited["revision"])
        result = self.run_command("create", **scope)
        self.assertEqual(self.run_command("create", **scope)["object_ref"], result["object_ref"])
        raster = self.workflow.inspect(limited["document_id"], region=region)["preview"]
        self.assertEqual(raster["reason"], "image_forbidden")
        self.assertEqual(self.port.create_count, 2)

    def test_canonical_provider_examples_compile_through_public_dispatch(self):
        for operation, (_, spec) in tool_registry.operations().items():
            with self.subTest(operation=operation):
                example = spec["example"]
                parameters = example.get("params",
                                         {key: value for key, value in example.items() if key in spec["parameters"]})
                result = self.run_command("plan", operation, parameters=parameters)
                self.assertEqual(result["status"], "ready", result.get("reason"))

    def test_a_catalog_card_with_two_operations_requires_explicit_selection(self):
        card_id = "kompas_ru-ru:cm_brandleader.html"
        params = tool_registry.spec_for("brand_leader")["example"]["params"]
        ambiguous = self.run_command("plan", card_id, parameters=params)
        self.assertEqual(ambiguous["status"], "operation_required")
        self.assertEqual(ambiguous["operations"], ["brand_leader", "mark_leader"])
        selected = self.run_command("plan", card_id, parameters=params, operation="brand_leader")
        self.assertEqual(selected["operation"], "brand_leader")

    def test_stale_revision_before_planning_never_persists_a_plan(self):
        self.port.docs[self.doc["path"]]["foreign"] = {
            "view": "main", "properties": {"native_type": "circle", "radius": 1}}
        before = self.workflow.journal.load(self.doc["document_id"])
        self.assert_error("stale_revision", lambda: self.run_command("create"))
        self.assertEqual(self.workflow.journal.load(self.doc["document_id"]), before)
        self.assertEqual(self.port.create_count, 0)

    def test_preview_revision_can_be_used_if_it_is_newer_than_the_detached_journal(self):
        self.port.docs[self.doc["path"]]["99"] = {
            "view": "main", "properties": {"native_type": "circle", "radius": 4}}
        preview = self.run_command("plan")
        self.assertNotEqual(preview["revision"], self.doc["revision"])
        self.assertEqual(self.workflow.journal.load(self.doc["document_id"])["revision"], self.doc["revision"])
        made = self.run_command("create", expected_revision=preview["revision"])
        self.assertEqual(made["status"], "verified")
        self.assertEqual(self.port.create_count, 1)

    def test_ui_only_routes_leave_state_alone(self):
        before = self.workflow.journal.load(self.doc["document_id"])
        for tool, parameters in (
                ("kompas_ru-ru:cm_create_main_remote_view.html", {}),
                ("dimension", {"kind": "diametral", "target": "circle", "position": [4, 2]}),
                ("hatch", {"outer": ["edge"], "spacing_mm": 2})):
            with self.subTest(tool=tool), patch.object(self.workflow, "apply", side_effect=AssertionError("Applied")):
                result = self.run_command("create", tool, parameters=parameters)
                self.assertEqual(result["status"], "background_unsupported", result)
                self.assertEqual(result["card"]["tool_id"], tool)
        self.assertEqual(self.workflow.journal.load(self.doc["document_id"]), before)

    def test_style_can_make_a_nominally_native_command_unavailable(self):
        before = self.workflow.journal.load(self.doc["document_id"])
        params = {"start": [0, 0], "end": [4, 0], "style": "Пользовательский стиль"}
        with patch.object(self.workflow, "plan", side_effect=AssertionError("Persisted unsupported plan")):
            result = self.run_command("create", "line", parameters=params)
        self.assertEqual(result["status"], "background_unsupported")
        self.assertEqual(result["plan"]["status"], "blocked_unverifiable")
        self.assertEqual(self.workflow.journal.load(self.doc["document_id"]), before)

    def test_hatch_boundary_geometry_uses_the_api_variant(self):
        params = {"boundary_loops": [[["circle", [5, 5], 3]]], "hatch_style": 0,
                  "raw_step": 2, "raw_angle_deg": 45, "area_hatch": True,
                  "sheet_angle": False, "hatch_base": [0, 0]}
        selection = self.run_command("plan", "hatch", parameters=params)
        self.assertEqual(selection["status"], "ready")
        self.assertEqual(selection["plan"]["operations"][0]["writer"], "api")
        unsupported = self.run_command("create", "hatch", parameters={**params, "area_hatch": False})
        self.assertEqual(unsupported["status"], "background_unsupported")
        self.assertEqual(unsupported["reason"], "unsupported_hatch_type")
        self.assertEqual(self.port.create_count, 0)

    def test_official_parameter_defaults_fix_the_variant(self):
        linear = "kompas_ru-ru:cm_diml.html"
        diametral = "kompas_ru-ru:cm_dimd.html"
        params = {"start": [0, 0], "end": [4, 0], "position": [2, 3]}
        result = self.run_command("plan", linear, parameters=params)
        self.assertEqual(result["parameters"]["kind"], "linear")
        self.assert_error("invalid_command_parameter", lambda: self.run_command(
            "plan", diametral, parameters={**params, "kind": "linear"}))
        result = self.run_command("plan", diametral, parameters={"position": [4, 2], "target": "circle"})
        self.assertEqual(result["status"], "background_unsupported")

    def test_radial_dimension_uses_verified_support_without_recreating_it(self):
        circle = self.run_command("create", "circle", object_id="support",
                                  parameters={"center": [1, 1], "radius": 2})
        params = {"target": "support", "position": [4, 2]}
        result = self.run_command("create", "kompas_ru-ru:cm_dimr.html", parameters=params,
                                  expected_revision=circle["revision"], idempotency_key="dimension")
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["properties"]["target"], circle["object_ref"])
        self.assertEqual(self.port.create_count, 2)
        self.assertEqual([op["group"] for op in result["plan"]["operations"]], ["references", "default"])

    def test_panel_visibility_and_conflicts(self):
        for fields in ({"Параметр окружности": "Радиус"},
                       {"Форма контура": "Прямоугольник"},
                       {"Автосортировка": "Включена"},
                       {"radius": 4}, {"diameter": 9}):
            with self.subTest(fields=fields), self.assertRaises(CadError):
                self.run_command("plan", parameters={**PANEL, **fields})

    def test_edit_uses_existing_native_reference(self):
        made = self.run_command("create")
        with patch.object(self.port, "snapshot", wraps=self.port.snapshot) as read:
            result = self.run_command("edit", parameters={"Радиус": 6}, object_ref=made["object_ref"],
                                      expected_revision=made["revision"], idempotency_key="edit")
            self.assertEqual(read.call_count, 3)  # Live revision, writer preflight, independent readback.
        self.assertEqual(result["status"], "verified", result)
        self.assertEqual(result["object_ref"], made["object_ref"])
        self.assertEqual(result["properties"]["diameter"], 12)
        self.assertEqual((self.port.create_count, self.port.writes), (1, 1))

    def test_edit_never_uses_a_stale_view_as_authorization(self):
        made = self.run_command("create")
        args = dict(object_ref=made["object_ref"], parameters={"Радиус": 6},
                    expected_revision=made["revision"], idempotency_key="edit")
        self.assert_error("invalid_target", lambda: self.run_command("edit", **args, view="other"))
        self.port.docs[self.doc["path"]][made["object_ref"]]["view"] = "other"
        self.assert_error("stale_revision", lambda: self.run_command("edit", **args))
        self.assertEqual(self.port.writes, 0)

    def test_edit_fields_disallow_the_wrong_variant_before_a_cad_call(self):
        with patch.object(self.port, "snapshot", side_effect=AssertionError("Premature CAD call")):
            for operation, params in (("line", {"Конечная точка": [5, 6]}),
                                      ("kompas_ru-ru:cm_dimr.html", {"Первая стрелка": "Засечка"}),
                                      ("dimension", {"kind": "radial", "arrow_type1": "notch"})):
                with self.subTest(operation=operation):
                    result = self.run_command("edit", operation, parameters=params, object_ref="41")
                    self.assertEqual(result["reason"], "api_edit_unavailable")

    def test_attached_document_never_requests_a_grant(self):
        path = Path(self.doc["path"]).with_name("visible.cdw")
        path.write_bytes(b"{}")
        doc = self.workflow.document("attach", path)
        with patch.object(self.workflow.control, "request", side_effect=AssertionError("Handed off")):
            result = self.run_command("create", document_id=doc["document_id"],
                                      expected_revision=doc["revision"])
        self.assertEqual(result["status"], "background_unsupported", result)
