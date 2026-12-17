"""One catalog command through document-addressed API readers and writers."""

from copy import deepcopy
import math

from .common import CadError, digest
from .edit_workflow import require_no_edit, reserved_edit_keys
from .geometry import arc_geometry, number, point
from .native_hatch import BOUNDARY_FIELDS
from .planning import PARAMS, compile_plan
from .workflow import nonempty
from .workflow_observations import policy_of, refresh, scope


API_ONLY = {"writers": ["api"], "readers": ["api"]}
BACKGROUND_POLICY = {"writers": ["api"], "readers": ["api", "image"]}
_CIRCLE = {"form": ["circle"]}
_RECTANGLES = {"form": ["rectangle", "rounded_rectangle"]}
_PANEL = {
    "Центр контура": {"parameter": "center"},
    "Форма контура": {"parameter": "form", "enum": {
        "Окружность": "circle", "Прямоугольник": "rectangle",
        "Скругленный прямоугольник": "rounded_rectangle"}},
    "Параметр окружности": {"parameter": "circle_input_mode",
                           "enum": {"Диаметр": "diameter", "Радиус": "radius"},
                           "visible_when": _CIRCLE, "input_only": True},
    "Диаметр": {"parameter": "diameter", "visible_when": {**_CIRCLE, "circle_input_mode": ["diameter"]}},
    "Радиус": {"parameter": "radius", "visible_when": {**_CIRCLE, "circle_input_mode": ["radius"]}},
    "Высота": {"parameter": "height", "visible_when": _RECTANGLES},
    "Ширина": {"parameter": "width", "visible_when": _RECTANGLES},
    "Радиус скругления": {"parameter": "fillet_radius", "visible_when": {"form": ["rectangle"]}},
    "Текст": {"parameter": "text", "visible_when": {"auto_sorted": [False]}},
    "Дополнительный текст": {"parameter": "additional_text", "visible_when": {"auto_sheet": [False], "auto_zone": [False]}},
    "Автосортировка": {"parameter": "auto_sorted", "enum": {"Включена": True, "Выключена": False}},
    "Полка": {"parameter": "shelf_direction",
              "enum": {"Вправо": "right", "Влево": "left", "Вверх": "up", "Вниз": "down"}},
    "Точка начала полки": {"parameter": "shelf_start", "aliases": ["Начало полки"]},
}


_ARROW_NAMES = {"Стрелка": "arrow", "Без стрелки": "none", "Засечка": "notch",
                "Открытая стрелка": "open", "Закрытая стрелка": "closed", "Точка": "dot"}
_DIMENSION_ARROWS = {"Первая стрелка": {"parameter": "arrow_type1", "enum": _ARROW_NAMES},
                     "Вторая стрелка": {"parameter": "arrow_type2", "enum": _ARROW_NAMES}}
_STYLE = {"Стиль": {"parameter": "style", "aliases": ["Стиль линии"]}}
_ENDS = {"Начальная точка": {"parameter": "start"}, "Конечная точка": {"parameter": "end"}}
_ANGLE = {"Угол": {"parameter": "angle_deg", "aliases": ["Угол наклона"]}}
_TEXT = {"Текст": {"parameter": "text"}}
_AUTO = {"Автосортировка": _PANEL["Автосортировка"]}
_ARROW = {"Стрелка": {"parameter": "arrow_type", "enum": _ARROW_NAMES}}
_SHELF = {"Начало полки": {"parameter": "shelf", "aliases": ["Точка начала полки"]}}
_BRANCHES = {**_ARROW, **_SHELF, "Ответвления": {"parameter": "branches"}}
_DIMENSION = {
    "Первая точка привязки": {"parameter": "start"}, "Вторая точка привязки": {"parameter": "end"},
    "Положение размерной линии": {"parameter": "position"}, "Размерная надпись": {"parameter": "dimension_label"},
}
_DIMENSION_SHELF = {**_DIMENSION, **_SHELF, "Полка": _PANEL["Полка"],
                    "Размещение размерной надписи": {"parameter": "text_placement", "enum": {
                        "Автоматическое": "automatic", "Ручное": "manual", "На полке": "shelf"}}}
_VIEW_LABEL = {**_TEXT, **_AUTO, **_ARROW, "Дополнительный текст": {"parameter": "additional_text"}}
_LABELS = {
    "remote_element": _PANEL,
    "tolerance": {"Положение рамки": {"parameter": "position"}, "Острие": {"parameter": "tip"},
                  "Знак": {"parameter": "sign"}, "Значение": {"parameter": "value"}, "База": {"parameter": "base"}},
    "line": {**_ENDS, **_STYLE, "Длина": {"parameter": "length", "input_only": True, "units": "mm"},
             "Угол наклона": {"parameter": "angle_deg", "input_only": True, "units": "deg", "aliases": ["Угол"]}},
    "circle": {**_STYLE, "Центр": {"parameter": "center", "aliases": ["Центр окружности"]},
               "Радиус": {"parameter": "radius"},
               "Диаметр": {"parameter": "diameter", "input_only": True, "units": "mm"},
               "Параметр окружности": {"parameter": "circle_input_mode", "input_only": True,
                                       "enum": {"Диаметр": "diameter", "Радиус": "radius"}},
               "Точки": {"parameter": "points", "input_only": True,
                         "description": "Концы диаметра или три точки на окружности, без центра и размера."}},
    "arc": {**_ENDS, **_STYLE, "Промежуточная точка": {"parameter": "through", "aliases": ["Третья точка"]}},
    "rectangle": {**_STYLE, **_ANGLE, "Первая вершина": {"parameter": "origin"},
                  "Высота": {"parameter": "height"}, "Ширина": {"parameter": "width"}},
    "spline": {**_STYLE, "Вершины": {"parameter": "points", "aliases": ["Точки"]}},
    "contour": {**_STYLE, "Сегменты": {"parameter": "segments"}, "Замкнутый": {"parameter": "closed"}},
    "axis_line": _ENDS,
    "wave_line": {**_ENDS, "Количество полуволн": {"parameter": "half_waves_count"}},
    "broken_line": {**_ENDS, "Количество изломов": {"parameter": "breaks_count"},
                    "Смещение изломов": {"parameter": "break_displacement"}},
    "center_mark": {"Центр": {"parameter": "center"}, "Оси": {"parameter": "axes"},
                    "Объект": {"parameter": "target"}, "Длины полуосей": {"parameter": "semi_axis_lengths"}},
    "position_leader": {**_TEXT, **_SHELF, "Острие": {"parameter": "tip"}},
    "dimension": {**_DIMENSION, "Вид размера": {"parameter": "kind", "enum": {
                    "Линейный": "linear", "Радиальный": "radial", "Диаметральный": "diametral"}},
                  "Тип": {"parameter": "orientation", "visible_when": {"kind": ["linear"]}, "enum": {
                    "Параллельно объекту": "aligned", "Горизонтальный": "horizontal", "Вертикальный": "vertical"}},
                  "Центр": {"parameter": "center", "visible_when": {"kind": ["radial"]}},
                  "Радиус": {"parameter": "radius", "visible_when": {"kind": ["radial"]}},
                  "Объект": {"parameter": "target", "visible_when": {"kind": ["radial", "diametral"]}},
                  **{k: {**v, "visible_when": {"kind": ["linear"]}} for k, v in _DIMENSION_ARROWS.items()}},
    "angular_dimension": {**_DIMENSION_SHELF, **_DIMENSION_ARROWS, "Вершина угла": {"parameter": "center"},
                          "Тип": {"parameter": "angle_type", "enum": {"Минимальный угол": "minimum"}}},
    "break_line_dimension": _DIMENSION_SHELF,
    "leader": {**_BRANCHES, **_AUTO,
               "Полка": {"parameter": "shelf_direction", "enum": {**_PANEL["Полка"]["enum"], "Без полки": "none"}},
               "Над полкой": {"parameter": "text_on_shelf"}, "Под полкой": {"parameter": "text_under_shelf"},
               "Обработка по контуру": {"parameter": "around"}},
    "brand_leader": {**_BRANCHES, **_TEXT, "Направление": {"parameter": "sign_direction",
                                                           "enum": {"Влево": "left", "Вправо": "right"}}},
    "mark_leader": {**_BRANCHES, **_TEXT},
    "change_leader": {**_BRANCHES, **_TEXT, "Высота знака": {"parameter": "sign_height_mm"},
                      "Длина выноски": {"parameter": "leader_length_mm"}},
    "drawing_text": {**_ANGLE, "Надпись": {"parameter": "text", "aliases": ["Текст"]},
                     "Шрифт": {"parameter": "font_name"}, "Точка привязки": {"parameter": "position"},
                     "Курсив": {"parameter": "italic"}, "Высота шрифта": {"parameter": "font_height_mm"},
                     "Зеркальное отражение": {"parameter": "mirrored"},
                     # The direction describes the text relative to the anchor, not the anchored edge.
                     "Размещение текста": {"parameter": "allocation", "enum": {"Справа": 0, "По центру": 1, "Слева": 2}}},
    "datum_base": {**_TEXT, **_AUTO, "Положение знака": {"parameter": "position"},
                   "Положение рамки": {"parameter": "label_position"}},
    "roughness": {**_TEXT, **_SHELF, **_ARROW, **_ANGLE, "Положение знака": {"parameter": "position"},
                  "Способ обработки": {"parameter": "process_text"}, "Обработка по контуру": {"parameter": "around"},
                  "Полка": {"parameter": "shelf_direction", "enum": {"Вправо": "right", "Влево": "left"}}},
    "view_arrow": {**_VIEW_LABEL, **_ENDS, "Точка привязки надписи": {"parameter": "label_position"}},
    "cut_line": {**_VIEW_LABEL, "Вершины": {"parameter": "points"},
                 "Сторона стрелок": {"parameter": "arrow_side", "enum": {"Слева": "left", "Справа": "right"}}},
    "hatch": {"Границы": {"parameter": "boundary_loops"}, "Базовая точка": {"parameter": "hatch_base"},
              "Стиль": {"parameter": "hatch_style"}, "Шаг": {"parameter": "raw_step"},
              "Угол": {"parameter": "raw_angle_deg"}, "Угол относительно листа": {"parameter": "sheet_angle"},
              "Тип": {"parameter": "area_hatch", "enum": {"Область": True, "Полоса": False}}},
}


def panel_aliases(operation):
    """Return the accepted panel labels and enum translations for command discovery."""
    return deepcopy(_LABELS.get(operation, {}))


def _fold(value):
    return " ".join(value.casefold().replace("ё", "е").split())


def _fingerprint(value):
    try:
        return digest(value)
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise CadError("invalid_argument", "В параметрах нужны конечные значения JSON.") from exc


def _circle_parameters(values, command_input):
    """Translate the unambiguous v24 input modes to the same API7 centre/radius pair."""
    required = command_input.get("points")
    if "points" in values:
        points = values.pop("points")
        if (not isinstance(points, list) or len(points) not in (2, 3) or
                (required is not None and required != len(points)) or
                {"center", "radius", "diameter", "circle_input_mode"} & values.keys()):
            raise CadError("invalid_command_parameter", "Укажите только концы диаметра или три точки окружности.",
                           {"field": "points", "command_input": command_input})
        pts = [point(p, "points") for p in points]
        if len(pts) == 2:
            a, b = pts
            values["center"] = [x / 2 + y / 2 for x, y in zip(a, b)]
            values["radius"] = number(math.dist(a, b) / 2, "radius")
        else:
            geometry = arc_geometry(*pts)
            values.update(center=geometry["center"], radius=geometry["radius"])
        if values["radius"] <= 0:
            raise CadError("invalid_command_parameter", "Точки диаметра совпадают.")
    elif required:
        raise CadError("invalid_command_parameter", "Для выбранной команды нужны точки окружности.",
                       {"field": "points", "command_input": command_input})
    if "diameter" in values:
        if "radius" in values:
            raise CadError("invalid_command_parameter", "Задайте либо диаметр, либо радиус окружности.")
        values["radius"] = number(values.pop("diameter"), "diameter") / 2


def _line_parameters(values):
    if not {"angle_deg", "length"} & values.keys():
        return
    if (not {"start", "angle_deg", "length"} <= values.keys() or
            {"end", "x1", "x2", "y1", "y2"} & values.keys()):
        raise CadError("invalid_command_parameter", "Укажите начало, длину и угол без второй точки.")
    start = point(values["start"], "start")
    length = number(values.pop("length"), "length")
    if length <= 0:
        raise CadError("invalid_command_parameter", "Длина отрезка должна быть положительной.")
    angle = number(values.pop("angle_deg"), "angle_deg") % 360
    axes = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}
    direction = axes.get(angle) or (math.cos(math.radians(angle)), math.sin(math.radians(angle)))
    values["end"] = point([x + length * d for x, d in zip(start, direction)], "end")


def _parameters(operation, raw, defaults, *, command_input=None):
    if not isinstance(raw, dict) or not all(isinstance(name, str) for name in raw):
        raise CadError("invalid_argument", "parameters должен быть объектом JSON с именованными полями.")
    specs = _LABELS.get(operation, {})
    names = {_fold(name): row["parameter"] for label, row in specs.items()
             for name in (label, *row.get("aliases", ()))}
    enums = {row["parameter"]: {_fold(label): value for label, value in row["enum"].items()}
             for row in specs.values() if "enum" in row}
    result = {}
    for name, value in raw.items():
        field = names.get(_fold(name), name)
        if isinstance(value, str) and field in enums:
            value = enums[field].get(_fold(value), value)
        if field in result and _fingerprint(result[field]) != _fingerprint(value):
            raise CadError("invalid_command_parameter", "Два значения для одного поля команды.", {"field": field})
        result[field] = value
    if operation == "dimension" and isinstance(result.get("kind"), str):
        kinds = {"radius": "radial", "diameter": "diametral", "diametric": "diametral"}
        result["kind"] = kinds.get(result["kind"], result["kind"])
    for field, value in defaults.items():
        if field in result and result[field] != value:
            raise CadError("invalid_command_parameter", "Параметр расходится с выбранной командой КОМПАСа.",
                           {"field": field, "expected": value})
        result[field] = value
    if operation in ("remote_element", "circle") and "circle_input_mode" in result:
        selector = result.pop("circle_input_mode")
        if (selector not in ("diameter", "radius") or result.get("form", "circle") != "circle"
                or {name for name in ("diameter", "radius", "through") if name in result} != {selector}):
            raise CadError("invalid_command_parameter", "Режим ввода окружности должен соответствовать полю размера.",
                           {"field": "circle_input_mode"})
    command_input = command_input or {}
    if operation == "circle":
        _circle_parameters(result, command_input)
    if operation == "line":
        _line_parameters(result)
    if operation == "cut_line" and "min_points" in command_input:
        if not isinstance(result.get("points"), list) or len(result["points"]) < command_input["min_points"]:
            raise CadError("invalid_command_parameter", "Для сложного разреза нужно хотя бы три вершины.")
    return result


def _card_ref(tool_id, card=None):
    ref = {"tool": "cad_commands", "action": "describe", "tool_id": tool_id}
    if card and "source" in card:
        ref["source"] = card["source"]
    return ref


def _unsupported(card, reason, **details):
    return {"status": "background_unsupported", "code": "background_unsupported", "reason": reason,
            "write_status": "not_applied", "card": card, **details}


def _saved_plan(state, key, request, expected):
    """Reuse the exact plan of a committed or interrupted request."""
    if key in state.get("reserved_run_keys", ()) or key in reserved_edit_keys(state):
        raise CadError("idempotency_conflict", "Ключ уже принадлежит другому запросу.")
    run = state["runs"].get(key)
    if run is None:
        return None
    plan_id = run["plan_id"]
    spec = state["plans"][plan_id]
    selected = [row for row in spec["plan"]["operations"] if row["group"] == run["group"]]
    if (len(selected) != 1 or run["group"] != "default" or spec["policy"] not in (API_ONLY, BACKGROUND_POLICY)
            or selected[0].get("provenance", {}).get("background_request_sha256") != request
            or run["initial_revision"] != expected):
        raise CadError("idempotency_conflict", "Ключ уже связан с другим запросом.")
    if run.get("window_request") or state.get("step"):
        raise CadError("window_busy", "В документе ожидается завершение ранее выданного шага.")
    return {**spec["plan"], "document_id": state["id"], "plan_id": plan_id, "revision": expected}


def _support_rows(state, kind, parameters):
    """Reuse compiled curve geometry as context in a group that is never applied."""
    keys = [parameters["target"]] if "target" in parameters else []
    if kind == "hatch" and not BOUNDARY_FIELDS.intersection(parameters):
        outer, islands = parameters.get("outer"), parameters.get("islands")
        if isinstance(outer, list):
            keys.extend(outer)
        if isinstance(islands, list):
            for ring in islands:
                keys.extend(ring if isinstance(ring, list) else [ring])
    rows = []
    for name in dict.fromkeys(key for key in keys if isinstance(key, str)):
        known = state["known"].get(name, {})
        op = known.get("op", {})
        if known.get("ref") and op.get("op") in ("line", "circle", "arc"):
            params = {field: value for field, value in op["params"].items() if field in PARAMS[op["op"]]}
            rows.append({"id": name, "op": op["op"], "view": op["view"], "group": "references", "params": params})
    return rows


class BackgroundCommands:
    """Plan one command, create it, or edit a native object without window handoff.

    Geometry and lengths in parameters use view_mm. Creation returns both the
    compiled plan and the workflow's observed result. An edit accepts the
    object_ref from that result or a document inspection.
    """

    def __init__(self, workflow, guide):
        self.workflow = workflow
        self.guide = guide

    def run(self, action, tool_id, document_id=None, view=None, parameters=None,
            object_ref=None, object_id=None, expected_revision=None, idempotency_key=None,
            operation=None):
        if action not in ("plan", "create", "edit"):
            raise CadError("invalid_action", "Доступны plan, create и edit.")
        nonempty(tool_id, "tool_id")
        try:
            card = self.guide.query("describe", tool_id=tool_id)
        except CadError as exc:
            if exc.code != "catalog_entry_not_found":
                raise
            return _unsupported(_card_ref(tool_id), "tool_not_mapped")
        help_ref = _card_ref(tool_id, card)
        routes = {row["operation"]: row for row in card["execution"] if row["route"] == "typed"}
        if not routes:
            return _unsupported(help_ref, "no_typed_route")
        if operation is None and len(routes) > 1:
            return {"status": "operation_required", "code": "operation_required", "card": help_ref,
                    "operations": sorted(routes), "write_status": "not_applied"}
        operation = next(iter(routes)) if operation is None else nonempty(operation, "operation")
        if operation not in routes:
            raise CadError("invalid_operation", "Операция не соответствует выбранной карточке.",
                           {"card": help_ref, "operations": sorted(routes)})
        route = routes[operation]
        params = _parameters(operation, {} if parameters is None else parameters,
                             route.get("parameter_defaults", {}),
                             command_input=route.get("command_input") if action != "edit" else None)
        variant = "boundary_loops" if operation == "hatch" and BOUNDARY_FIELDS.intersection(params) else params.get("kind")
        variants = route.get("variants", {})
        capabilities = variants.get(variant, {}) if isinstance(variant, str) else {}
        writers = capabilities.get("writers", route["writers"])
        if operation == "remote_element" and "formatted_text" in params:
            return _unsupported(help_ref, "panel_formatting_requires_ui", operation=operation)
        if ("api" not in writers or capabilities.get("status", route["status"]) in
                ("unsupported", "unavailable", "disabled")):
            return _unsupported(help_ref, "api_writer_unavailable", operation=operation)
        if action == "edit" and "edit" not in route:
            return _unsupported(help_ref, "api_edit_unavailable", operation=operation)
        if action == "edit" and "edit_fields" in route:
            allowed = set(route["edit_fields"])
            selector = {"kind"} if "edit_kinds" in route else set()
            if (not params.keys() & allowed or params.keys() - allowed - selector or
                    ("kind" in params and selector and params["kind"] not in route["edit_kinds"])):
                return _unsupported(help_ref, "api_edit_unavailable", operation=operation,
                                    edit_fields=route["edit_fields"], edit_kinds=route.get("edit_kinds"))

        nonempty(document_id, "document_id")
        if action != "plan" or expected_revision is not None:
            nonempty(expected_revision, "expected_revision")
        if action != "plan" or idempotency_key is not None:
            nonempty(idempotency_key, "idempotency_key")
        if view is not None:
            nonempty(view, "view")
        if action == "edit":
            nonempty(object_ref, "object_ref")
            if object_id is not None:
                raise CadError("invalid_argument", "Для правки используйте нативный object_ref.")
        elif object_ref is not None:
            raise CadError("invalid_argument", "object_ref предназначен для edit. Укажите опору в parameters.")
        if object_id is not None:
            nonempty(object_id, "object_id")

        flow = self.workflow
        flow._available()
        request = _fingerprint([operation, view, params, object_id])
        schema = {"parameters": route["parameters"], "panel_aliases": panel_aliases(operation)}
        response = {"action": action, "tool_id": tool_id, "document_id": document_id, "operation": operation,
                    "frame": "view_mm", "units": "mm", "parameters": params, "schema": schema, "card": help_ref}
        with flow.journal.gate():
            state = flow.journal.load(document_id)
            descriptor = state["descriptor"]
            if descriptor["mode"] != flow.backend.mode:
                raise CadError("wrong_backend", "Документ зарегистрирован для другого исполнителя.")
            if descriptor.get("shared_document") or descriptor.get("visible") is True:
                return _unsupported(help_ref, "hidden_document_required", operation=operation)
            if descriptor.get("read_only"):
                return _unsupported(help_ref, "document_read_only", operation=operation)
            policy = flow._current_policy(state) if action == "edit" else state["policy"]
            if any("api" not in policy[channel] for channel in API_ONLY):
                return _unsupported(help_ref, "document_policy_excludes_api", operation=operation)
            if state.get("step"):
                raise CadError("window_busy", "В документе ожидается завершение ранее выданного шага.")
            if action == "edit":
                if view is not None:
                    # Check the requested view against its exact journal revision.
                    # edit() still takes a live snapshot, checks the revision,
                    # and the writer checks the scope again immediately before Update.
                    snapshot = state["snapshot"]
                    if (expected_revision != state["revision"] or
                            digest(scope(snapshot)) != state.get("fingerprint")):
                        snapshot = flow._read(state, API_ONLY)
                    current = snapshot["objects"].get(object_ref)
                    if current and current.get("view") != view:
                        raise CadError("invalid_target", "Объект находится в другом виде.",
                                       {"view": current["view"], "object_ref": object_ref})
            else:
                require_no_edit(state)
                plan = _saved_plan(state, idempotency_key, request, expected_revision) if action == "create" else None
                if plan is None:
                    initial_revision = state["revision"]
                    try:
                        compiled, routes_policy = self._preview(state, view, operation, params, object_id,
                                                                idempotency_key, request, expected_revision)
                    except CadError as exc:
                        if operation != "hatch" or exc.code not in ("unsupported_hatch_type", "unsupported_style"):
                            raise
                        return _unsupported(help_ref, exc.code, operation=operation, message=exc.message)
                    preview = {**compiled, "document_id": state["id"], "revision": state["revision"]}
                    if not self._api_plan(compiled):
                        return _unsupported(help_ref, "api_plan_unavailable", operation=operation, plan=preview)
                    if action == "plan":
                        return {**response, "status": preview["status"], "write_status": "not_applied",
                                "revision": preview["revision"], "plan": preview,
                                "view": preview["operations"][-1]["view"], "object_id": preview["operations"][-1]["id"]}
                    # A detached plan may have observed a newer revision than the journal.
                    # Commit that observation through the normal invalidation/recovery
                    # path. apply() still reads independently before writing.
                    flow._available()
                    if state["revision"] != initial_revision or any(
                            row.get("recovery_absence") for row in state["known"].values()):
                        snapshot = state["snapshot"]
                        state = flow.journal.load(document_id)
                        flow._refresh(state, snapshot)
                        self._check_revision(state["revision"], expected_revision)
                    plan = flow._store_plan(state, compiled, routes_policy)
        if action == "edit":
            try:
                result = flow.edit(document_id, object_ref, operation, params, expected_revision, idempotency_key)
            except CadError as exc:
                if exc.code != "unsupported_edit":
                    raise
                return _unsupported(help_ref, "api_edit_unavailable", operation=operation, details=exc.details)
            return {**response, **result, "result": result}

        if not self._api_plan(plan):
            return _unsupported(help_ref, "api_plan_unavailable", operation=operation, plan=plan)
        result = flow.apply(document_id, plan["plan_id"], expected_revision, idempotency_key)
        entity = next(iter(result["operations"]), {})
        properties = {key: row["observed"] for key, row in entity.get("verification", {}).get("properties", {}).items()
                      if row.get("observed") is not None}
        return {**response, "status": result["status"], "write_status": entity.get("write_status", "unknown"),
                "revision": result["revision"], "initial_revision": expected_revision, "plan_id": plan["plan_id"],
                "view": plan["operations"][-1]["view"], "object_id": entity.get("id"), "object_ref": entity.get("ref"),
                "properties": properties, "plan": plan, "result": result}

    def _preview(self, state, view, operation, params, object_id, key, request, expected):
        flow = self.workflow
        snap = flow._read(state, API_ONLY)
        refresh(state, snap)  # Only this detached journal snapshot is changed.
        self._check_revision(state["revision"], expected)
        descriptor = state["descriptor"]
        views = snap.get("views", descriptor["views"])
        if view is None:
            if len(views) != 1:
                raise CadError("invalid_argument", "Укажите имя вида из описания документа.",
                               {"views": list(views)})
            view = next(iter(views))
        object_id = object_id or f"command-{digest([key, request])[:24]}"
        row = {"id": object_id, "op": operation, "params": params,
               "provenance": {"background_request_sha256": request}}
        payload = {"frame": "view_mm", "view": view, "operations": [*_support_rows(state, operation, params), row]}
        sheets = snap.get("sheets", descriptor.get("sheets"))
        policy = policy_of(BACKGROUND_POLICY, state["policy"])
        plan = compile_plan(payload, {**descriptor, "views": views, "sheets": sheets}, flow._capabilities(), policy)
        return plan, policy

    @staticmethod
    def _check_revision(revision, expected):
        if expected is not None and expected != revision:
            raise CadError("stale_revision", "Редакция документа изменилась. Нужен свежий осмотр.",
                           {"revision": revision})

    @staticmethod
    def _api_plan(plan):
        # Raster inspection remains available after execution. Per-property image
        # evidence would let Workflow ask for a window after an incomplete readback.
        return plan["status"] == "ready" and all(
            row["writer"] == "api" and all(channels == ["api"] for channels in row["readers"].values())
            for row in plan["operations"])
