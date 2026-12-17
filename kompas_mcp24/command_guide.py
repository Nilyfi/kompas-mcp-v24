"""Join the installed v24 help topics to the capabilities of the current MCP connection."""
from __future__ import annotations

from . import tool_registry
from .command_catalog import CommandCatalog, MAX_PAGE_SIZE
from .common import CadError
from .detail_geometry import ARROW_POSITIONS, HEAD_PARAMETERS, PLACEMENTS, SHELF_DIRECTIONS
from .navigator import EXAMPLES, command_card
from .planning import PARAMS


# A help page can describe multiple commands, and identical titles occur in 2D and 3D.
# Keys here identify a specific command or anchor of the main v24 help installation.
COMMAND_PAGES = {
    "line": ("1418_postroenie_otrezkov_.html#otr_dve_tochki",),
    "circle": ("1432_okruznosti.html#okr_po_centru_i_tochke", "1432_okruznosti.html#okr_po_dvum_tochkam",
               "1432_okruznosti.html#okr_po_trem_tochkam"),
    "arc": ("1436_postroenie_dug.html#duga_po_trem_tochkam",),
    "spline": ("spline_postroenie.html#spline_by_points",),
    "center_mark": ("cm_centre_marker.html",),
    "hatch": ("cm_hatch.html",),
    "position_leader": ("cm_positionleader.html",),
    "dimension": ("cm_diml.html", "cm_dimr.html", "cm_dimr_from_centre.html", "cm_dimd.html"),
    "contour": ("cm_assemblycontour.html",),
    "cut_line": ("liniya_razreza.html", "liniya_razreza.html#mult_sec_line"),
}
DIMENSION_KINDS = {"cm_diml.html": "linear", "cm_dimr.html": "radial",
                   "cm_dimr_from_centre.html": "radial", "cm_dimd.html": "diametral"}
DOCUMENT_COMMANDS = {
    "kompas_ru-ru:cm_createsheetview.html": "views",
    "kompas_ru-ru:cm_sheettitleblock.html": "layout.stamp_cells",
}
FIELD_HINTS = {
    "start": "Начальная точка [x,y].", "end": "Конечная точка [x,y].",
    "through": "Промежуточная точка на нужной ветви дуги.",
    "center": "Координаты центра [x,y].", "radius": "Положительный радиус.",
    "style": "Имя стиля линии КОМПАСа, например Основная, Осевая или Тонкая.",
    "points": "Точки интерполяции в порядке обхода.", "target": "id связанного объекта в плане.",
    "axes": "Направления осей horizontal, vertical.", "tip": "Координаты острия.",
    "shelf": "Координаты начала полки.", "text": "Точный текст обозначения.",
    "seed": "Внутренняя точка области.", "outer": "Упорядоченные id рёбер наружной границы.",
    "islands": "Списки id рёбер внутренних петель.", "probes": "Точки проверки металла и пустот.",
    "angle_deg": "Угол в градусах.", "spacing_mm": "Шаг штриховки в мм.",
    "boundary_loops": "Петли из числовых рёбер line, arc и circle, прочитанные у IHatch.",
    "hatch_style": "Числовой номер стиля штриховки КОМПАСа.", "area_hatch": "Признак штриховки области.",
    "sheet_angle": "Отсчёт угла относительно листа.", "hatch_base": "Базовая точка штриховки.",
    "raw_step": "Шаг или коэффициент по типу штатного стиля IHatch.", "raw_angle_deg": "Угол IHatch в градусах.",
    "kind": "Вид размера linear, radial или diametral.", "position": "Опорная точка размерной линии.",
    "orientation": "Ориентация измерения horizontal, vertical или aligned.",
    "dimension_label": "Поля надписи sign, sign_font, auto_nominal, nominal_text, prefix, suffix, text_under.",
    "dimension_layout": "Режим размещения текста, полка и стрелки по прочитанным свойствам размера.",
    "semi_axis_lengths": "Вылеты полуосей в мм вида. Для одной оси укажите две длины, для двух осей четыре.",
    "x1": "X начальной точки отрезка, вместе с y1, x2, y2.", "y1": "Y начальной точки отрезка.",
    "x2": "X конечной точки отрезка.", "y2": "Y конечной точки отрезка.",
}


def _fold(value):
    return str(value).casefold().replace("ё", "е").strip()


def _pages(operation):
    if operation in COMMAND_PAGES:
        return COMMAND_PAGES[operation]
    info = tool_registry.spec_for(operation)
    return tuple(info.get("command_help_ids", info.get("help_ids", ())[:1]))


def command_input(operation, tool_id):
    """Distinguish v24 variants sharing one underlying API object."""
    if not tool_id.startswith("kompas_ru-ru:"):
        return None
    member = tool_id.partition(":")[2]
    if operation == "circle" and member in COMMAND_PAGES["circle"]:
        size = {"okr_po_dvum_tochkam": 2, "okr_po_trem_tochkam": 3}.get(member.partition("#")[2])
        if size:
            return {"points": size, "description": "Концы диаметра." if size == 2 else "Три точки окружности.",
                    "example": {"points": [[0, 0], [10, 0], [5, 5]][:size]}}
        return {"points": 0, "description": "Центр и радиус или диаметр."}
    if operation == "cut_line" and member == "liniya_razreza.html#mult_sec_line":
        return {"min_points": 3, "description": "Только обозначение, без нового вида."}
    return None


def _native_card(operation):
    if operation in tool_registry.operations():
        spec = tool_registry.spec_for(operation)
        return {key: spec[key] for key in ("title", "aliases", "parameters", "ui_parameters", "sources", "example",
                                           "input_only_fields", "evidence_fields", "coordinate_fields")
                if key in spec}
    row = command_card(operation)
    parameters = {key: {"description": FIELD_HINTS.get(key, key)} for key in sorted(PARAMS[operation])}
    aliases = {"spline": ["Сплайн по точкам"], "arc": ["Дуга по трем точкам"],
               "circle": ["Окружность по центру и точке", "Окружность по двум точкам",
                          "Окружность по трем точкам"]}.get(operation, [])
    if operation == "dimension":
        parameters.update({name: {**schema, "condition": "kind=linear"} for name, schema in HEAD_PARAMETERS.items()})
        parameters["dimension_layout"].update(type="object", required=["text_placement"], properties={
            "text_placement": {"enum": list(PLACEMENTS), "description": "Для автоматического текста проверяется отступ размерной линии line_offset_mm."},
            "shelf_direction": {"enum": list(SHELF_DIRECTIONS), "description": "В режиме shelf выберите направление полки."},
            "arrow_position": {"enum": list(ARROW_POSITIONS), "description": "Размещение стрелок относительно выносных линий."},
        }, condition="kind=linear или kind=radial (только shelf)")
        aliases = ["Линейный размер", "Размерная линия", "Радиальный размер", "Диаметральный размер"]
    return {"title": row["title"], "aliases": aliases, "sources": [row["source"]], "example": EXAMPLES[operation],
            "description": row["parameters"], "verification": row["verify"],
            "parameters": parameters}


class CommandGuide:
    def __init__(self, workflow, archives=()):
        from .background_commands import panel_aliases

        self.workflow = workflow
        self.operations = sorted({*PARAMS, *tool_registry.operations()})
        self.page_map = {}
        self.labels = {}
        self.titles = {}
        for operation in self.operations:
            for page in _pages(operation):
                self.page_map.setdefault("kompas_ru-ru:" + page, []).append(operation)
            card = _native_card(operation)
            self.titles[operation] = card["title"]
            names = [operation, card["title"], *card.get("aliases", ())]
            fields = list(card["parameters"])
            for label, spec in panel_aliases(operation).items():
                fields.extend((label, spec["parameter"], *spec.get("aliases", ())))
            self.labels[operation] = ({_fold(name) for name in names}, _fold(" ".join(names)), _fold(" ".join(fields)))
        self.catalog = CommandCatalog(archives, preferred_ids=self.page_map)

    @property
    def mode(self):
        return self.workflow.backend.mode

    def _native_execution(self, operation, detailed=False, *, caps=None):
        cap = (self.workflow._capabilities() if caps is None else caps).get(operation, {})
        available_writers = {writer for variant in (cap, *cap.get("variants", {}).values())
                             if variant.get("status", cap.get("status")) not in ("unsupported", "unavailable", "disabled")
                             for writer in variant.get("writers", ())}
        background = self.mode in ("shared", "kompas") and "api" in available_writers
        editable = background and cap.get("edit") is True
        execution = {"operation": operation, "route": "typed", "document_types": ["drawing_2d"],
                     "mode": self.mode, "available": bool(available_writers), "writers": cap.get("writers", []),
                     "plan": "cad_plan", "apply": "cad_apply", "inspect": "cad_inspect",
                     "background_command": "cad_command", "uses_window": False,
                     "background_available": background,
                     "status": cap.get("status", "unavailable_in_mode")}
        if editable:
            execution["edit"] = "cad_edit"
            if "edit_fields" in cap:
                execution["edit_fields"] = list(cap["edit_fields"])
            if operation == "dimension":
                execution["edit_kinds"] = ["linear"]
        if detailed:
            execution.update(_native_card(operation))
            from .background_commands import panel_aliases
            labels = panel_aliases(operation)
            if labels:
                execution["panel_aliases"] = labels
            execution["readers"] = cap.get("readers", {})
            execution["variants"] = cap.get("variants", {})
            execution["coordinate_frame"] = "view_mm"
            if self.mode in ("shared", "kompas", "inspect"):
                execution["placement_check"] = "cad_layout"
        return execution

    def _attach(self, item, page_map, detailed=False, *, caps=None):
        native = page_map.get(item["tool_id"], ())
        if native and caps is None:
            caps = self.workflow._capabilities()
        routes = [self._native_execution(operation, detailed, caps=caps) for operation in native]
        if item["tool_id"].startswith("kompas_ru-ru:"):
            dim_kind = DIMENSION_KINDS.get(item["tool_id"].split(":", 1)[1])
            for entry in routes:
                if entry["operation"] == "dimension" and dim_kind:
                    entry["parameter_defaults"] = {"kind": dim_kind}
                    if dim_kind not in entry.get("edit_kinds", ()):
                        for field in ("edit", "edit_fields", "edit_kinds"):
                            entry.pop(field, None)
                    variant = caps.get("dimension", {}).get("variants", {}).get(dim_kind)
                    if variant and "writers" in variant:
                        entry["writers"] = variant["writers"]
                        entry["available"] = bool(variant["writers"])
                        entry["background_available"] = self.mode in ("shared", "kompas") and "api" in variant["writers"]
                inputs = command_input(entry["operation"], item["tool_id"])
                if inputs:
                    entry["command_input"] = inputs
        document_field = DOCUMENT_COMMANDS.get(item["tool_id"])
        if document_field:
            routes.append({"route": "document_on_create", "tool": "cad_document", "action": "create",
                           "field": "metadata." + document_field, "uses_window": False,
                           "available": self.mode in ("kompas", "shared"),
                           "input": "blank_metadata из ответа cad_document(open/status) или собственная структура."})
        if item["kind"] in ("command", "application_command"):
            routes.append({"route": "assisted_ui", "tool": "cad_ui_command", "action": "prepare",
                           "tool_id": item["tool_id"], "uses_window": True,
                           "available": self.mode == "shared" and not getattr(self.workflow.backend, "private", False),
                           "requires": "Видимое целевое окно, подходящий документ и доступный интерфейс КОМПАСа."})
        if not routes:
            routes.append({"route": "documentation", "available": True})
        return {**item, "execution": routes}

    def _native_page(self, operation, caps, *, detailed=False):
        return {"tool_id": operation, "title": self.titles[operation], "kind": "command",
                "contexts": ["2d"], "execution": [self._native_execution(operation, detailed, caps=caps)]}

    def _matches(self, words):
        exact, by_name, by_field = [], [], []
        query = " ".join(words)
        for operation, (names, label, fields) in self.labels.items():
            if query in names:
                exact.append(operation)
            elif all(word in label for word in words):
                by_name.append(operation)
            elif all(word in fields or word in label for word in words):
                by_field.append(operation)
        return exact + by_name + by_field

    def query(self, action, query=None, tool_id=None, section=None, offset=0, limit=20, *, kind=None):
        if not isinstance(action, str) or action not in ("sections", "list", "search", "describe", "stats", "help"):
            raise CadError("invalid_catalog_action", "Доступны sections, list, search, describe, help и stats.")
        if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= MAX_PAGE_SIZE:
            raise CadError("invalid_pagination", f"Нужны offset от 0 и limit от 1 до {MAX_PAGE_SIZE}.")
        if action == "describe" and tool_id in self.operations:
            card = self._native_page(tool_id, self.workflow._capabilities(), detailed=True)
            return {**card,
                    "official_tool_ids": ["kompas_ru-ru:" + name for name in _pages(tool_id)]}
        if section == "mcp" and action in ("list", "search"):
            if kind not in (None, "command"):
                return {"items": [], "total": 0, "offset": offset, "limit": limit, "next_offset": None}
            words = _fold(query or "").split() if action == "search" else []
            if action == "search" and (not isinstance(query, str) or not words or len(query) > 300):
                raise CadError("invalid_query", "Укажите название, параметр или идентификатор команды.")
            matching = self._matches(words) if words else self.operations
            caps = self.workflow._capabilities()
            items = [self._native_page(name, caps) for name in matching[offset:offset + limit]]
            return {"items": items, "total": len(matching), "offset": offset,
                    "limit": limit, "next_offset": offset + limit if offset + limit < len(matching) else None}

        result = self.catalog.query(action, query, tool_id, section, offset, limit, kind=kind)
        if action == "help":
            return result
        if action == "sections":
            return {**result, "native_section": "mcp"}
        if action == "stats":
            return {**result, "typed_operations": list(self.operations), "typed_total": len(self.operations),
                    "native_section": "mcp"}
        if action == "describe":
            return self._attach(result, self.page_map, True)
        caps = self.workflow._capabilities()
        output = {**result, "items": [self._attach(row, self.page_map, caps=caps) for row in result["items"]]}
        if action == "search":
            matches = self._matches(_fold(query).split())
            output["typed_matches"] = [self._native_page(name, caps) for name in matches[:limit]]
        return output
