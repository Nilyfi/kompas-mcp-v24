import asyncio
import copy
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kompas_mcp24.common import CadError
from kompas_mcp24.workflow import Workflow


class Catalog:
    def query(self, action, *, tool_id):
        assert action == "describe"
        if tool_id == "remote":
            return {"tool_id": tool_id, "title": "Выносной элемент", "kind": "command",
                    "contexts": ["drawing", "fragment"], "sections": ["Обозначения"],
                    "source": "https://help.ascon.ru/KOMPAS/24/ru-RU/cm_remote_element.html",
                    "parameters": [], "parameter_status": "documented", "related": []}
        return {"tool_id": tool_id, "title": "Команда из справки", "kind": "command",
                "contexts": ["drawing", "part", "assembly"], "sections": ["Команды"],
                "source": "https://help.ascon.ru/KOMPAS/24/ru-RU/example.html",
                "parameters": [{"label": "Расстояние"}], "parameter_status": "documented", "related": []}


class VisibleBackend:
    mode = "shared"

    def __init__(self, workspace):
        self.workspace = workspace
        self.views = {"system": {"native_view": 0, "origin": [0, 0], "scale": 1, "angle_deg": 0}}
        self.objects = {}
        self.view = 0
        self.modified = False
        self.change_stamp = 1
        self.binding = "open-document"

    def open_document(self, path, create, metadata):
        return {"mode": self.mode, "instance": "kompas:test", "path": str(path),
                "pid": 41, "document_uid": "document", "views": self.views,
                "shared_document": metadata["shared_document"], "visible": True}

    def capabilities(self):
        return {}

    def snapshot(self, descriptor):
        return {"source": "kompas_api7", "objects": copy.deepcopy(self.objects), "complete": True,
                "scope_complete": True, "inventory_complete": True, "views": copy.deepcopy(self.views), "active_view": self.view,
                "modified": self.modified, "change_stamp": self.change_stamp}

    def observe_ui_target(self, path, document_uid=None, binding=None):
        if binding is not None and binding != self.binding:
            raise CadError("stale_document", "Active document has been replaced")
        kind = "drawing" if Path(path).suffix == ".cdw" else "part"
        return {"path": str(path), "instance": "kompas:test", "pid": 41, "hwnd": 42, "frame_hwnd": 43,
                "document_ref": "9", "document_uid": document_uid, "binding": self.binding,
                "document_type": kind, "view": self.view if kind == "drawing" else None,
                "modified": self.modified, "change_stamp": self.change_stamp, "disk": [0, 1, 2, 3]}


class UiCommandTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.backend = VisibleBackend(self.root)
        self.workflow = Workflow(self.root / "state", self.backend)
        self.drawing = self.root / "drawing.cdw"
        self.drawing.touch()
        self.document = self.workflow.document("attach", path=self.drawing)

    def session(self):
        from kompas_mcp24.ui_commands import CommandSession
        return CommandSession(self.workflow, Catalog())

    def prepare(self, operation_id="operation", **options):
        request = {"tool_id": "command", "document_id": self.document["document_id"],
                   "operation_id": operation_id, **options}
        return self.session().command("prepare", **request)

    def handoff(self, **options):
        waiting = self.prepare(**options)
        self.assertEqual(waiting["status"], "approval_required")
        self.assertNotIn("token", waiting)
        self.workflow.control.grant(waiting["request"]["id"], "ui")
        result = self.prepare(**options)
        self.assertEqual(result["status"], "ui_required")
        return result

    def receipt(self, result, **extra):
        step = result["step"]
        identity = ("operation_id", "instance", "revision", "view")
        receipt = {key: step[key] for key in identity}
        target = "document_id" if step.get("document_id") else "path"
        return {**receipt, target: step[target], "status": "completed", **extra}

    def test_generic_command_verifies_independently_observed_object(self):
        handoff = self.handoff(parameters={"Расстояние": 20},
                               expect={"effect": "added", "native_type": "circle", "properties": {"radius": 20}})
        self.assertEqual(handoff["step"]["fields"][0]["value"], 20)
        self.assertEqual(self.prepare(parameters={"Расстояние": 20},
                                      expect={"effect": "added", "native_type": "circle",
                                              "properties": {"radius": 20}})["token"], handoff["token"])
        self.backend.objects["100"] = {"view": "system", "properties": {"native_type": "circle", "radius": 20}}
        result = self.session().resume(handoff["token"], self.receipt(handoff))
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["readback"]["objects"]["100"]["properties"]["radius"], 20)
        with self.assertRaises(CadError) as replay:
            self.session().resume(handoff["token"], self.receipt(handoff))
        self.assertEqual(replay.exception.code, "invalid_token")
        self.assertEqual(self.session().command("status", operation_id="operation")["status"], "verified")

    def test_receipt_without_live_changes_never_verifies(self):
        handoff = self.handoff()
        receipt = self.receipt(handoff, object_ref="100",
                               observations=[{"property": "radius", "observed": 20, "evidence_ref": "ui:panel"}])
        result = self.session().resume(handoff["token"], receipt)
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["automatic_retry"])
        self.assertEqual(self.prepare()["status"], "unknown")

    def test_changed_revision_revokes_pending_approval(self):
        waiting = self.prepare()
        self.workflow.control.grant(waiting["request"]["id"], "ui")
        self.backend.objects["100"] = {"view": "system", "properties": {"native_type": "circle", "radius": 20}}
        result = self.prepare()
        self.assertEqual(result["status"], "stale_revision")
        self.assertEqual(self.workflow.control.status()["request"]["state"], "cancelled")

    def test_id_cannot_change_parameters_or_target(self):
        self.prepare(parameters={"Расстояние": 20})
        with self.assertRaises(CadError) as conflict:
            self.prepare(parameters={"Расстояние": 30})
        self.assertEqual(conflict.exception.code, "idempotency_conflict")

    def test_only_one_handoff_in_joint_window(self):
        self.handoff()
        with self.assertRaises(CadError) as busy:
            self.prepare(operation_id="other")
        self.assertEqual(busy.exception.code, "window_busy")
        with self.workflow.journal.connection() as conn:
            claims = conn.execute("SELECT instance,kind FROM coordination.claims").fetchall()
        self.assertEqual(claims, [("kompas-window:41", "ui_command")])

    def test_ordinary_workflow_can_neither_open_nor_claim_window_during_handoff(self):
        self.handoff()
        other = Workflow(self.root / "other", self.backend)
        for workflow in (self.workflow, other):
            with self.assertRaises(CadError) as busy:
                workflow.document("attach", path=self.root / "other.cdw")
            self.assertEqual(busy.exception.code, "window_busy")

    def test_preflight_reads_live_revision_even_when_expected_is_from_same_journal(self):
        self.backend.change_stamp = 2
        with self.assertRaises(CadError) as stale:
            self.prepare(expected_revision=self.document["revision"])
        self.assertEqual(stale.exception.code, "stale_revision")
        self.assertIsNone(self.workflow.control.status()["request"])

    def test_approval_and_baseline_are_distinct_for_open_model(self):
        path = self.root / "model.m3d"
        path.touch()
        request = {"tool_id": "command", "path": str(path), "operation_id": "model"}
        waiting = self.session().command("prepare", **request)
        self.workflow.control.grant(waiting["request"]["id"], "ui")
        handoff = self.session().command("prepare", **request)
        self.assertEqual(handoff["step"]["document_type"], "part")
        self.assertIsNone(handoff["step"]["view"])
        self.backend.modified = True
        self.backend.change_stamp += 1
        result = self.session().resume(handoff["token"], self.receipt(handoff))
        self.assertEqual(result["status"], "partial")
        self.assertTrue(result["readback"]["document_change_observed"])
        self.assertEqual(result["readback"]["basis"], "kompas_document_state")

    def test_paused_handoff_cannot_reissue_token_or_verify(self):
        handoff = self.handoff()
        self.workflow.control.pause()
        with self.assertRaises(CadError) as paused:
            self.prepare()
        self.assertEqual(paused.exception.code, "shared_paused")
        result = self.session().resume(handoff["token"], self.receipt(handoff))
        self.assertEqual(result["status"], "needs_review")
        self.assertFalse(result["automatic_retry"])
        self.assertEqual(self.workflow.control.status()["request"]["state"], "uncertain")
        status = self.session().command("status", operation_id="operation")
        self.assertTrue(status["window_release_pending"])
        with self.workflow.journal.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM coordination.claims").fetchone()[0], 1)
        self.workflow.control.release(status["request"]["id"])
        self.assertFalse(self.session().command("status", operation_id="operation")["window_release_pending"])
        with self.workflow.journal.connection() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM coordination.claims").fetchone()[0], 0)

    def test_pause_while_rechecking_live_step_blocks_replay_token(self):
        handoff = self.handoff()
        read = self.backend.snapshot

        def pause(descriptor):
            self.workflow.control.pause()
            return read(descriptor)

        with patch.object(self.backend, "snapshot", side_effect=pause), self.assertRaises(CadError) as paused:
            self.prepare()
        self.assertEqual(paused.exception.code, "shared_paused")
        status = self.session().resume(handoff["token"], self.receipt(handoff))
        self.assertTrue(status["window_release_pending"])

    def test_expiry_during_replay_scan_requires_release(self):
        import time
        handoff = self.handoff()
        read = self.backend.snapshot
        clock = [time.time()]

        def delay(descriptor):
            clock[0] = handoff["step"]["expires_at"] + 1
            return read(descriptor)

        with patch.object(self.backend, "snapshot", side_effect=delay), patch(
                "kompas_mcp24.ui_commands.time.time", side_effect=lambda: clock[0]):
            status = self.prepare()
        self.assertEqual(status["status"], "needs_review")
        self.assertNotIn("token", status)
        self.assertTrue(status["window_release_pending"])

    def test_remote_element_panel_checks_shape_conditions(self):
        options = {"tool_id": "remote", "parameters": {"Центр контура": [12, 8],
                   "Форма контура": "Окружность", "Параметр окружности": "Радиус", "Радиус": 4,
                   "Полка": "Вправо", "Начало полки": [20, 13], "Текст": "А", "Автосортировка": False}}
        result = self.handoff(**options)
        fields = {field["label"]: field for field in result["step"]["fields"]}
        self.assertTrue(fields["Радиус"]["available"])
        self.assertFalse(fields["Диаметр"]["available"])
        self.assertFalse(fields["Высота"]["available"])
        self.assertEqual(fields["Полка"]["value"], "Вправо")
        self.assertIn("нового вида", result["step"]["instruction"])
        self.backend.objects["100"] = {"view": "system", "properties": {
            "native_type": "remote_element", "center": [12, 8], "form": "circle", "radius": 4,
            "shelf_direction": "right", "shelf_start": [20, 13], "text": "А", "auto_sorted": False}}
        readback = self.session().resume(result["token"], self.receipt(result))
        self.assertEqual(readback["status"], "verified")
        self.assertEqual(readback["readback"]["checks"]["shelf_start"]["observed"], [20, 13])

    def test_reject_bad_panel_before_any_observation_or_request(self):
        examples = [
            ("remote", {"Форма контура": "Окружность", "Высота": 5}),
            ("remote", {"Радиус": 3, "Диаметр": 6}),
            ("remote", {"Радиус": 3, "Ширина": 5}),
            ("remote", {"Радиус скругления": 4, "Высота": 7}),
            ("remote", {"Центр контура": [5, True]}),
            ("remote", {"Центр контура": [5, 6], "Начало полки": [5, 6]}),
            ("kompas_ru-ru:cm_dimd.html", {"Первая стрелка": "Стрелка"}),
            ("kompas_ru-ru:cm_text.html", {"Высота шрифта": -2}),
            ("kompas_ru-ru:cm_text.html", {"Шрифт": "GOST", "font_name": "Другой"}),
            ("kompas_ru-ru:cm_text.html", {"Курсив": 1}),
            ("kompas_ru-ru:cm_base.html", {"Положение знака": [1, 2], "Положение рамки": [1, 2]}),
            ("kompas_ru-ru:cm_base.html", {"Автосортировка": "Включена", "Текст": "А"}),
            ("kompas_ru-ru:cm_text.html", {"position": [5, float("nan")]}),
        ]
        with patch.object(self.backend, "snapshot") as snapshot, patch.object(self.backend, "observe_ui_target") as target:
            for tool_id, params in examples:
                with self.subTest(params=params), self.assertRaises(CadError):
                    self.prepare(tool_id=tool_id, parameters=params)
            snapshot.assert_not_called()
            target.assert_not_called()
        self.assertIsNone(self.workflow.control.status()["request"])

    def test_text_fields_and_operator_checklist(self):
        step = self.handoff(tool_id="kompas_ru-ru:cm_text.html", parameters={
            "Надпись": "Б", "  ШРИФТ ": "GOST type AU", "Курсив": True, "Высота шрифта": 5})
        expected = {"text": "Б", "font_name": "GOST type AU", "italic": True, "font_height_mm": 5}
        self.assertEqual(step["step"]["expect"], {"native_type": "drawing_text", "effect": "added",
                                                 "properties": expected})
        self.assertEqual(step["step"]["view_context"]["scale"], 1)
        self.assertIn("Создать объект", step["step"]["instruction"])
        self.backend.objects["101"] = {"view": "system", "properties": {
            "native_type": "drawing_text", **expected, "italic": False}}
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["readback"]["checks"]["italic"]["status"], "mismatch")

    def test_dimension_variant_derived_from_exact_help_page(self):
        step = self.handoff(tool_id="kompas_ru-ru:cm_diml.html", parameters={
            "Первая стрелка": "Засечка", "Вторая стрелка": "Открытая стрелка"})
        expected = {"kind": "linear", "arrow_type1": "notch", "arrow_type2": "open"}
        self.assertEqual(step["step"]["expect"]["properties"], expected)
        self.backend.objects["101"] = {"view": "system", "properties": {"native_type": "dimension", **expected}}
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "verified")

    def test_ui_readback_compares_only_specified_dimension_label_fields(self):
        step = self.handoff(tool_id="kompas_ru-ru:cm_diml.html", parameters={
            "Размерная надпись": {"prefix": "2×"}, "Тип": "Горизонтальный"})
        self.backend.objects["101"] = {"view": "system", "properties": {
            "native_type": "dimension", "kind": "linear", "orientation": "horizontal",
            "dimension_label": {"prefix": "2×", "auto_nominal": True, "sign": 0}}}
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "verified")
        self.assertEqual(result["readback"]["checks"]["dimension_label"]["expected"], {"prefix": "2×"})

    def test_linear_dimension_tracks_signed_offset_when_text_can_slide(self):
        fields = {"Первая точка привязки": [0, 0], "Вторая точка привязки": [24, 0],
                  "Положение размерной линии": [10, -5], "Тип": "Горизонтальный",
                  "dimension_layout": {"text_placement": "automatic"}}
        step = self.handoff(tool_id="kompas_ru-ru:cm_diml.html", parameters=fields)
        self.assertEqual(step["step"]["expect"]["properties"]["line_offset_mm"], -5)
        self.assertNotIn("position", step["step"]["expect"]["properties"])
        self.backend.objects["101"] = {"view": "system", "properties": {
            "native_type": "dimension", "kind": "linear", "orientation": "horizontal",
            "start": [0, 0], "end": [24, 0], "position": [12, -5], "line_offset_mm": -5,
            "dimension_layout": {"text_placement": "automatic", "arrow_position": "outside"}}}
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "verified")

    def test_ui_prepares_derived_geometry_and_checks_arc_branch(self):
        line = "kompas_ru-ru:1418_postroenie_otrezkov_.html#otr_dve_tochki"
        circle = "kompas_ru-ru:1432_okruznosti.html#okr_po_dvum_tochkam"
        arc = "kompas_ru-ru:1436_postroenie_dug.html#duga_po_trem_tochkam"
        with self.assertRaises(CadError):
            self.prepare(tool_id=circle, parameters={"Точки": [[1, 0], [1, 1], [0, 0]]})
        for operation, page, fields, measured in [
                ("line", line, {"Начальная точка": [1, 2], "Длина": 8, "Угол": 90},
                 {"start": [1, 2], "end": [1, 10]}),
                ("circle", circle, {"Точки": [[-2, 0], [2, 0]]}, {"center": [0, 0], "radius": 2})]:
            step = self.handoff(operation_id=operation, tool_id=page, parameters=fields)
            self.assertEqual(step["step"]["expect"]["properties"], measured)
            self.backend.objects[operation] = {"view": "system", "properties": {"native_type": operation, **measured}}
            result = self.session().resume(step["token"], self.receipt(step))
            self.assertEqual(result["status"], "verified")
        for ccw in (True, False):
            step = self.handoff(operation_id="arc" + str(ccw), tool_id=arc, parameters={
                "Начальная точка": [1, 0], "Промежуточная точка": [0, 1], "Конечная точка": [-1, 0]})
            curve = {"start": [1, 0], "end": [-1, 0], "center": [0, 0], "radius": 1, "ccw": ccw}
            self.backend.objects["arc" + str(ccw)] = {"view": "system", "properties": {
                "native_type": "arc", **curve, "through": curve}}
            result = self.session().resume(step["token"], self.receipt(step))
            self.assertEqual(result["status"], "verified" if ccw else "needs_review")

    def test_unmapped_field_cannot_be_confirmed_by_matching_known_properties(self):
        step = self.handoff(tool_id="kompas_ru-ru:cm_text.html",
                            parameters={"Надпись": "Б", "Неизвестный параметр": 4})
        self.assertEqual(step["step"]["unchecked_fields"], ["Неизвестный параметр"])
        self.backend.objects["102"] = {"view": "system", "properties": {"native_type": "drawing_text", "text": "Б"}}
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "partial")

    def test_explicit_checks_supplement_panel_but_cannot_replace_it(self):
        expect = {"effect": "added", "native_type": "leader", "properties": {"shelf_direction": "none"}}
        with self.assertRaises(CadError) as error:
            self.prepare(tool_id="kompas_ru-ru:cm_leader.html", parameters={"Полка": "Вправо"}, expect=expect)
        self.assertEqual(error.exception.code, "invalid_expectation")
        step = self.handoff(tool_id="kompas_ru-ru:cm_leader.html", parameters={"Стрелка": "Стрелка"}, expect=expect)
        self.assertEqual(step["step"]["expect"]["properties"], {"shelf_direction": "none", "arrow_type": "arrow"})

    def test_edit_by_reference_is_bound_to_consent_and_same_entity(self):
        self.backend.objects.update({ref: {"view": "system", "properties": {
            "native_type": "drawing_text", "text": "А", "position": [x, 20]}} for ref, x in [("101", 15), ("102", 50)]})
        expect = {"effect": "changed", "object_ref": "102", "native_type": "drawing_text", "properties": {}}
        step = self.handoff(tool_id="kompas_ru-ru:cm_text.html", parameters={"Надпись": "Б"}, expect=expect)
        self.assertEqual(step["step"]["expect"]["object_ref"], "102")
        self.assertEqual(step["step"]["target_object"]["properties"]["position"], [50, 20])
        self.assertIn("102", self.workflow.control.status()["request"]["operation"])
        self.assertIn("измен", step["step"]["instruction"].lower())
        self.assertIn("Редактировать размещение", step["step"]["instruction"])
        self.backend.objects["101"]["properties"]["text"] = "Б"
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["reason"], "unexpected_object_ref")

    def test_ui_readback_derives_arrow_direction_instead_of_fixed_length(self):
        step = self.handoff(tool_id="kompas_ru-ru:cm_viewpointer.html",
                            parameters={"Начальная точка": [8, 8], "Конечная точка": [10, 8]})
        self.assertEqual(step["step"]["expect"]["properties"], {"start": [8, 8], "direction_deg": 0})
        self.backend.objects["101"] = {"view": "system", "properties": {
            "native_type": "view_arrow", "start": [8, 8], "end": [25, 8], "direction_deg": 360}}
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "verified")

    def test_ui_datum_checks_actual_support_in_active_view(self):
        tool = "kompas_ru-ru:cm_base.html"
        self.backend.objects["10"] = {"view": "system", "properties": {
            "native_type": "line", "start": [0, 0], "end": [5, 0]}}
        with self.assertRaises(CadError) as err:
            self.prepare(tool_id=tool, parameters={"Объект": "missing", "Текст": "А"})
        self.assertEqual(err.exception.code, "invalid_target")
        for i, status in enumerate(("verified", "needs_review", "partial")):
            step = self.handoff(operation_id=f"datum{i}", tool_id=tool, parameters={"Объект": "10", "Текст": "А"})
            self.assertEqual(step["step"]["support_object"]["properties"]["end"], [5, 0])
            props = {"native_type": "datum_base", "text": "А"}
            if i != 2:
                props["base_ref"] = "10" if i == 0 else None
            self.backend.objects[f"20{i}"] = {"view": "system", "properties": props}
            result = self.session().resume(step["token"], self.receipt(step))
            self.assertEqual(result["status"], status)

    def test_newly_unreadable_free_base_is_not_a_confirmed_edit(self):
        props = {"native_type": "datum_base", "text": "А", "base_ref": None}
        self.backend.objects["102"] = {"view": "system", "properties": props}
        step = self.handoff(tool_id="kompas_ru-ru:cm_base.html", parameters={"Текст": "Б"},
                            expect={"effect": "changed", "native_type": "datum_base", "properties": {}})
        props["text"] = "Б"
        del props["base_ref"]
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "partial")
        self.assertIn("base_ref", result["readback"]["other_changed_fields"])

    def test_ui_unrequested_mixed_text_style_drift_is_not_verified(self):
        props = {"native_type": "drawing_text", "text": "АБ",
                 "text_runs": [[{"text": "А", "italic": True}, {"text": "Б", "italic": False}]]}
        self.backend.objects["102"] = {"view": "system", "properties": props}
        step = self.handoff(tool_id="kompas_ru-ru:cm_text.html", parameters={"Надпись": "ВГ"},
                            expect={"effect": "changed", "native_type": "drawing_text", "properties": {}})
        props.update(text="ВГ", text_runs=[[{"text": "В", "italic": False}, {"text": "Г", "italic": True}]])
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["readback"]["other_changed_fields"], ["text_runs"])

    def test_edit_data_preserves_typography_and_requires_the_correct_dimension_kind(self):
        self.backend.objects["101"] = {"view": "system", "properties": {
            "native_type": "dimension", "kind": "diametral", "type_number": 13}}
        with self.assertRaises(CadError) as err:
            self.prepare(tool_id="kompas_ru-ru:cm_diml.html", parameters={"Первая стрелка": "Засечка"},
                         expect={"effect": "changed", "object_ref": "101", "native_type": "dimension", "properties": {}})
        self.assertEqual(err.exception.code, "invalid_target")
        props = {"native_type": "drawing_text", "text": "А", "italic": True}
        self.backend.objects["102"] = {"view": "system", "properties": props}
        step = self.handoff(tool_id="kompas_ru-ru:cm_text.html", parameters={"Надпись": "Б"},
                            expect={"effect": "changed", "native_type": "drawing_text", "properties": {}})
        self.assertEqual(step["step"]["expect"]["object_ref"], "102")
        props.update(text="Б", italic=False)
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["readback"]["other_changed_fields"], ["italic"])

    def test_edit_no_credit_for_unrelated_field_change_or_replaced_entity(self):
        self.backend.objects["101"] = {"view": "system", "stable_id": "id1", "properties": {
            "native_type": "drawing_text", "text": "А", "position": [22, 16]}}
        expect = {"effect": "changed", "object_ref": "101", "native_type": "drawing_text",
                  "properties": {"text": "А"}}
        step = self.handoff(expect=expect)
        self.backend.objects["101"]["properties"]["position"] = [28, 16]
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "needs_review")
        self.assertEqual(result["readback"]["changed_fields"], ["position"])
        expect["properties"]["text"] = "Б"
        step = self.handoff(operation_id="operation2", expect=expect)
        self.backend.objects["101"]["properties"]["text"] = "Б"
        self.backend.objects["101"]["stable_id"] = "id2"
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "needs_review")

    def test_edit_one_text_and_remove_after_confirmed_readback(self):
        self.backend.objects["101"] = {"view": "system", "properties": {"native_type": "drawing_text", "text": "А"}}
        expect = {"effect": "changed", "object_ref": "101", "native_type": "drawing_text",
                  "properties": {"text": "Б"}}
        step = self.handoff(expect=expect)
        self.backend.objects["101"]["properties"]["text"] = "Б"
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "verified")
        step = self.handoff(operation_id="operation2", expect={**expect, "effect": "removed"})
        self.assertIn("удал", step["step"]["instruction"].lower())
        del self.backend.objects["101"]
        result = self.session().resume(step["token"], self.receipt(step))
        self.assertEqual(result["status"], "verified")

    def test_edit_reject_inactive_wrong_missing_or_ambiguous_ref_before_grant(self):
        self.backend.views["detail"] = {"native_view": 1, "origin": [10, 10], "scale": 2, "angle_deg": 0}
        self.backend.objects.update({"1": {"view": "detail", "properties": {"native_type": "drawing_text"}},
                                     "2": {"view": "system", "properties": {"native_type": "circle"}},
                                     "3": {"view": "system", "properties": {"native_type": "drawing_text"}},
                                     "4": {"view": "system", "properties": {"native_type": "drawing_text"}}})
        expect = {"effect": "changed", "native_type": "drawing_text", "properties": {"text": "Б"}}
        for update in ({"object_ref": "1"}, {"object_ref": "2"}, {"object_ref": "5"}, {"object_ref": ""},
                       {"object_ref": "3", "effect": "added"}, {"object_ref": "3", "effect": "removed"}, {}):
            with self.subTest(update=update), self.assertRaises(CadError):
                self.prepare(expect={**expect, **update})
        self.assertIsNone(self.workflow.control.status()["request"])

    def test_receipt_boolean_does_not_identify_system_view(self):
        handoff = self.handoff()
        outcome = self.session().resume(handoff["token"], self.receipt(handoff, view=False))
        self.assertEqual(outcome["status"], "needs_review")
        self.assertTrue(outcome["window_release_pending"])

    def test_new_view_does_not_prove_remote_element_link_or_scope(self):
        handoff = self.handoff(tool_id="remote", parameters={"Полка": "Влево"})
        self.backend.objects["100"] = {"view": "system", "properties": {
            "native_type": "remote_element", "shelf_direction": "left"}}
        self.backend.views["detail"] = {"native_view": 1, "origin": [10, 10], "scale": 2, "angle_deg": 0}
        self.backend.view = 1
        result = self.session().resume(handoff["token"], self.receipt(handoff))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["readback"]["new_views"], ["detail"])
        self.assertEqual(result["readback"]["checks"]["shelf_direction"]["status"], "matched")

    def test_consumed_token_with_changed_process_cannot_prove_geometry(self):
        handoff = self.handoff()
        self.backend.binding = "reopened-tab"
        result = self.session().resume(handoff["token"], self.receipt(handoff))
        self.assertEqual(result["reason"], "stale_document")
        self.assertEqual(result["status"], "needs_review")
        self.assertNotIn("readback", result)

    def test_cancel_resolves_request_if_broker_died_after_request_before_journal_ack(self):
        session = self.session()
        save = session._save

        def crash_after_request(record):
            if record.get("request_id"):
                raise KeyboardInterrupt
            save(record)

        request = {"operation_id": "crash-waiting", "document_id": self.document["document_id"],
                   "tool_id": "command"}
        with patch.object(session, "_save", side_effect=crash_after_request), self.assertRaises(KeyboardInterrupt):
            session.command("prepare", **request)
        self.assertEqual(self.workflow.control.status()["request"]["state"], "waiting")
        outcome = self.session().command("cancel", operation_id="crash-waiting")
        self.assertEqual(outcome["status"], "cancelled")
        self.assertEqual(self.workflow.control.status()["request"]["state"], "cancelled")

    def test_crash_before_taking_grant_does_not_leave_or_reissue_approval(self):
        waiting = self.prepare()
        self.workflow.control.grant(waiting["request"]["id"], "ui")
        with patch.object(self.workflow.control, "take", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.prepare()
        status = self.session().command("status", operation_id="operation")
        self.assertEqual(status["status"], "needs_review")
        self.assertFalse(status["window_release_pending"])
        self.assertEqual(self.workflow.control.status()["request"]["state"], "cancelled")

    def test_wire_routes_catalog_token_to_independent_reader(self):
        from kompas_mcp24.navigator import Navigator
        from kompas_mcp24.server import build_server

        async def round_trip():
            server = build_server(self.workflow, self.backend, Navigator())

            async def call(name, **arguments):
                result = await server.call_tool(name, arguments)
                self.assertFalse(result.isError)
                return result.structuredContent

            request = {"action": "prepare", "tool_id": "command", "document_id": self.document["document_id"],
                       "operation_id": "wire", "parameters": {"Расстояние": 17}}
            waiting = await call("cad_ui_command", **request)
            self.workflow.control.grant(waiting["request"]["id"], "ui")
            handoff = await call("cad_ui_command", **request)
            self.backend.objects["101"] = {"view": "system", "properties": {"native_type": "line"}}
            outcome = await call("cad_resume", token=handoff["token"], receipt=self.receipt(handoff))
            self.assertEqual(outcome["status"], "partial")
            self.assertEqual(outcome["readback"]["delta"]["added"], ["101"])

        with patch("kompas_mcp24.command_guide.CommandCatalog", return_value=Catalog()):
            asyncio.run(round_trip())

    def test_live_target_observation_rejects_reopened_document_even_with_same_reference(self):
        from kompas_mcp24.ui_command_port import observe_ui_target
        path = self.root / "fixture.m3d"
        path.write_bytes(b"fixture")
        frame = SimpleNamespace(Active=True, GetHWND=lambda: 43)
        first = SimpleNamespace(PathName=str(path), DocumentType=4, Reference=9, Changed=False,
                                Visible=True, ReadOnly=False)
        docs = [first]
        calls = SimpleNamespace(IsActiveProcessRunning=False, LastChangeDate=54295.85)
        app = SimpleNamespace(MainWindowHandle=42, ActiveDocument=first)
        gui = SimpleNamespace(IsWindowVisible=lambda hwnd: True, GetAncestor=lambda hwnd, mode: 42)
        port = SimpleNamespace(app=app, gui=gui, pid=41, verify=lambda: None,
                              process=None, desktop=SimpleNamespace(process=SimpleNamespace(
                                  GetWindowThreadProcessId=lambda hwnd: (2, 41))),
                              cast=lambda doc, interface: calls)
        session = SimpleNamespace(workspace=self.root, port=port, listed=lambda: docs,
                                  focus=lambda: (docs[0], None, 43, 42),
                                  require_idle=lambda doc: None, instance="kompas:test")
        prepared = observe_ui_target(session, path)
        self.assertEqual(prepared["document_type"], "part")
        docs[0] = copy.copy(first)
        docs[0].new_tab_marker = True
        app.ActiveDocument = docs[0]
        with self.assertRaises(CadError) as stale:
            observe_ui_target(session, path, binding=prepared["binding"])
        self.assertEqual(stale.exception.code, "stale_document")

    def test_view_number_on_unchanged_com_wrapper_can_change_during_observation(self):
        from kompas_mcp24.ui_command_port import observe_ui_target
        path = self.root / "fixture.frw"
        path.write_bytes(b"fixture")
        doc = SimpleNamespace(PathName=str(path), DocumentType=2, Reference=9, Changed=False,
                              Visible=True, ReadOnly=False)
        view = SimpleNamespace(Number=1, Reference=10)
        port = SimpleNamespace(app=SimpleNamespace(MainWindowHandle=42), pid=41, verify=lambda: None,
                               gui=SimpleNamespace(IsWindowVisible=lambda hwnd: True, GetAncestor=lambda hwnd, mode: 42),
                               desktop=SimpleNamespace(process=SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (2, 41))),
                               cast=lambda doc, interface: SimpleNamespace(LastChangeDate=54295.85))
        session = SimpleNamespace(workspace=self.root, port=port, listed=lambda: [doc],
                                  focus=lambda: (doc, view, 43, 42), instance="kompas:test",
                                  require_idle=lambda doc: setattr(view, "Number", 2))
        with self.assertRaises(CadError) as stale:
            observe_ui_target(session, path)
        self.assertEqual(stale.exception.code, "stale_revision")
        self.assertFalse(session.ui_command_bindings)
