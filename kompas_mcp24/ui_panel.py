"""Translate the active v24 command's panel into independent API7 checks."""

from . import dimension_label, tool_registry
from .background_commands import _parameters, panel_aliases
from .command_guide import DIMENSION_KINDS, _pages, command_input
from .common import CadError
from .designations import _direction
from .detail_geometry import HEAD_PARAMETERS
from .edit_workflow import _inactive_fields
from .geometry import arc_geometry, dimension_line_offset, is_number, is_point
from .planning import PARAMS


# Order matters: in v24 some panels automatically commit on picking a point.
# Each note is tied to the exact command, whose source is returned with the step.
CREATE_NOTES = {
    "kompas_ru-ru:cm_text.html": (
        "Сначала настройте угол, размещение и зеркальность. Задайте точку привязки, затем введите текст. "
        "Нажмите «Создать объект» и завершите команду. Щелчок вне рамки может начать вторую надпись."),
    "kompas_ru-ru:cm_base.html": (
        "Выберите опорный объект и проверьте его в поле «Объект». Для свободного знака укажите свободное место. "
        "Сверьте букву и положение рамки до указания точки знака. Последняя точка завершает создание базы."),
    "kompas_ru-ru:cm_diml.html": (
        "Укажите обе привязки, выберите тип размера, проверьте надпись и стрелки. "
        "Разместите размерную линию. При размещении на полке укажите ещё начало полки. Завершите команду."),
    "kompas_ru-ru:cm_leader.html": (
        "Сначала укажите остриё первой ветви и начало полки. Завершите ввод текста, задайте параметры "
        "и оставшиеся ответвления. Нажмите «Создать объект» и завершите команду."),
}


def _name(value):
    if not isinstance(value, str) or not value.strip():
        raise CadError("invalid_parameters", "Нужны непустые имена полей панели.")
    return " ".join(value.casefold().replace("ё", "е").split())


def remote(card):
    # Older standalone cards carried a URL instead of an archive identifier.
    return (card["tool_id"] == "kompas_ru-ru:cm_remote_element.html" or
            card.get("source") == "https://help.ascon.ru/KOMPAS/24/ru-RU/cm_remote_element.html")


def _operation(card, expect):
    if remote(card):
        return "remote_element"
    # Matching just a title or a filename can select a different 3D tool or
    # another construction mode on the same help page. Keep the anchor.
    candidates = [op for op in PARAMS.keys() | tool_registry.operations().keys()
                  if any(card["tool_id"] == "kompas_ru-ru:" + page for page in _pages(op))]
    if len(candidates) > 1 and expect:
        if expect["native_type"] not in candidates:
            raise CadError("invalid_expectation", "Выберите один из типов команды.", {"operations": sorted(candidates)})
        return expect["native_type"]
    return candidates[0] if len(candidates) == 1 else None


def _available(rules, values):
    if any(key in values and values[key] not in choices for key, choices in rules.items()):
        return False
    return True if all(key in values for key in rules) else None


def _validate(operation, values, schemas):
    # Partial edits need not supply all creation arguments. Check individual
    # panel values and contradictory choices without inventing missing inputs.
    if "dimension_label" in values:
        label = values["dimension_label"]
        if (not isinstance(label, dict) or not label or label.keys() - dimension_label.FIELDS or
                ("sign" in label and (type(label["sign"]) is not int or label["sign"] < 0)) or
                ("auto_nominal" in label and type(label["auto_nominal"]) is not bool) or
                (label.get("auto_nominal") is True and "nominal_text" in label)):
            raise CadError("invalid_dimension_label", "Проверьте поля размерной надписи.")
        values["dimension_label"] = {k: (v if k in ("sign", "auto_nominal") else dimension_label.text_value(v, k))
                                     for k, v in label.items()}
    for key, value in values.items():
        spec = schemas.get(key, {})
        kind = spec.get("type")
        if (value is None or
                (kind == "boolean" and type(value) is not bool) or
                (kind == "string" and not isinstance(value, str)) or
                (kind == "integer" and type(value) is not int) or
                (kind == "array" and not isinstance(value, list)) or
                (kind == "number" and not is_number(value)) or
                ("enum" in spec and value not in spec["enum"]) or
                (key in ("start", "end", "center", "through", "position", "origin", "shelf_start",
                         "shelf", "tip", "label_position") and not is_point(value)) or
                (key in ("width", "height", "radius", "diameter", "font_height_mm") and
                 (not is_number(value) or value == 0 or (value < 0 and operation != "rectangle"))) or
                (is_number(value) and (value < spec.get("minimum", value) or value > spec.get("maximum", value)
                                       or value <= spec.get("exclusiveMinimum", float("-inf"))))):
            raise CadError("invalid_parameters", "Проверьте значение поля панели.", {"field": key})
    if operation == "remote_element":
        circle = {"radius", "diameter", "through"} & values.keys()
        if (len(circle) > 1 or (circle and {"width", "height", "fillet_radius"} & values.keys())
                or any(2 * values.get("fillet_radius", 0) > values[k] for k in ("width", "height") if k in values)
                or ("center" in values and values["center"] == values.get("shelf_start"))):
            raise CadError("invalid_parameters", "Проверьте размеры контура и положение начала полки.")
    if operation in ("line", "view_arrow") and "start" in values and values["start"] == values.get("end"):
        raise CadError("invalid_parameters", "Начальная и конечная точки совпадают.")
    if operation == "datum_base" and "position" in values and values["position"] == values.get("label_position"):
        raise CadError("invalid_parameters", "Разведите положение знака и положение рамки.")
    if operation == "view_arrow" and {"start", "end"} <= values.keys():
        # KOMPAS sets the arrow length. The second point specifies its direction.
        values["direction_deg"] = _direction(values["start"], values.pop("end"))
    if operation == "arc" and {"start", "through", "end"} <= values.keys():
        arc_geometry(values["start"], values["through"], values["end"])
    if operation == "dimension" and values.get("kind") == "linear":
        if "orientation" in values and values["orientation"] not in ("horizontal", "vertical", "aligned"):
            raise CadError("invalid_parameters", "Проверьте направление линейного размера.")
        layout = values.get("dimension_layout", {})
        if not isinstance(layout, dict):
            raise CadError("invalid_parameters", "Настройки размещения передаются в dimension_layout.")
        if (layout.get("text_placement") == "automatic"
                and {"start", "end", "position", "orientation"} <= values.keys()):
            # Automatic text may slide parallel to the dimension line. Its
            # perpendicular offset, not the exact text anchor, is constrained.
            try:
                values["line_offset_mm"] = dimension_line_offset(values["start"], values["end"],
                                                                 values.pop("position"), values["orientation"])
            except ValueError as exc:
                raise CadError("invalid_parameters", str(exc)) from exc
            if not is_number(values["line_offset_mm"]):
                raise CadError("invalid_parameters", "Отступ размерной линии выходит за пределы чисел.")


def panel_plan(card, params, expect, drawing):
    """Keep instructions in panel notation and checks in native view millimetres."""
    operation = _operation(card, expect)
    aliases = panel_aliases(operation)
    if operation == "remote_element":
        aliases.setdefault("Дополнительный текст", {"parameter": "additional_text"})
    elif operation in ("datum_base", "roughness"):
        aliases.setdefault("Объект", {"parameter": "base_ref"})
    spec = tool_registry.spec_for(operation) if operation in tool_registry.operations() else {}
    schemas = HEAD_PARAMETERS if operation == "dimension" else spec.get("parameters", {})
    entries, labels = {}, {}
    for entry in card.get("parameters") or ():
        entry = {"name": entry} if isinstance(entry, str) else entry
        label = entry.get("name") or entry.get("label")
        if isinstance(label, str) and label.strip():
            entries[_name(label)] = {**entry, "label": label}
    for label, alias in aliases.items():
        key = _name(label)
        name = alias["parameter"]
        row = entries.setdefault(key, {"label": label, "evidence": "panel_alias"})
        row["parameter"] = name
        if "enum" in alias:
            row.setdefault("options", list(alias["enum"]))
        for alt in (label, name, *alias.get("aliases", ())):
            labels[_name(alt)] = key
    supplied, raw, unchecked = {}, {}, []
    for label, value in params.items():
        normalized = _name(label)
        key = labels.get(normalized, normalized)
        if key in supplied:
            raise CadError("invalid_parameters", "Одно поле панели указано дважды.", {"field": label})
        supplied[key] = value
        row = entries.setdefault(key, {"label": label, "evidence": "caller_supplied"})
        field = row.get("parameter", label)
        if "parameter" in row or field in schemas or field in PARAMS.get(operation, ()):
            row["parameter"] = field
            raw[field] = value
        elif operation:
            unchecked.append(label)
    kind = DIMENSION_KINDS.get(card["tool_id"].partition(":")[2]) if operation == "dimension" else None
    mode = command_input(operation, card["tool_id"]) if not expect or expect["effect"] == "added" else None
    values = _parameters(operation, raw, {"kind": kind} if kind else {}, command_input=mode) if operation else {}
    visible = dict(values)
    if operation == "remote_element" and "circle_input_mode" in raw:
        # The input switch has no persistent representation. _parameters has
        # already verified exactly one size consistent with the switch.
        visible["circle_input_mode"] = "diameter" if "diameter" in values else "radius"
    inactive = _inactive_fields(operation, visible)
    if operation in ("angular_dimension", "break_line_dimension") and "text_placement" not in visible:
        inactive -= {"shelf", "shelf_direction"}
    if inactive & raw.keys():
        raise CadError("inactive_parameter", "Параметр недоступен при выбранном режиме.",
                       {"fields": sorted(inactive & raw.keys())})
    for label, alias in aliases.items():
        row = entries[_name(label)]
        row["available"] = _available(alias.get("visible_when", {}), visible)
        if alias["parameter"] in inactive:
            row["available"] = False
        if operation == "circle" and mode:
            if alias["parameter"] == "points":
                row["available"] = bool(mode["points"])
            elif alias["parameter"] in ("center", "radius", "diameter", "circle_input_mode"):
                row["available"] = not mode["points"]
        if alias.get("input_only"):
            row["input_only"] = True
        if _name(label) in supplied and row["available"] is False:
            raise CadError("inactive_parameter", f"Поле «{label}» недоступно при выбранной форме или режиме.")
    for key, row in entries.items():
        row.setdefault("available", None)
        row["provided"] = key in supplied
        if row["provided"]:
            row["value"] = supplied[key]
    _validate(operation, values, schemas)
    if operation and drawing:
        if expect and expect["native_type"] != operation:
            raise CadError("invalid_expectation", "Тип проверки расходится с выбранной командой.",
                           {"native_type": operation})
        for key in spec.get("input_only_fields", ()):
            if key in values:
                unchecked.append(key)
                del values[key]
        if expect:
            for key, value in expect["properties"].items():
                if key in values and (value != values[key] or isinstance(value, bool) != isinstance(values[key], bool)):
                    raise CadError("invalid_expectation", "Поле проверки расходится с параметром панели.", {"field": key})
            expect = {**expect, "properties": {**values, **expect["properties"]}}
        elif values or operation == "remote_element":
            expect = {"effect": "added", "native_type": operation, "properties": values}
    return list(entries.values()), expect, unchecked
