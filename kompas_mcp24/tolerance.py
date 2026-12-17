"""One-row API7 form tolerance with separately observed table and leaders."""
import re

from .common import CadError
from . import native_composites

POINT = {"type": "array", "units": "mm", "minItems": 2, "maxItems": 2, "items": {"type": "number"}}
TOOLS = {"tolerance": {
    "type_number": 24, "title": "Допуск формы", "aliases": ["Рамка допуска", "Допуск формы и расположения"],
    "help_ids": ["cm_formtolerance.html"],
    "sources": ["https://help.ascon.ru/KOMPAS/24/ru-RU/cm_formtolerance.html",
                "https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/itolerance.html",
                "https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/itoleranceparam.html"],
    "parameters": {
        "position": {**POINT, "description": "Точка привязки горизонтальной рамки. BasePointPos = 2."},
        "sign": {"type": "integer", "enum": [23, 25, 26], "description": "Номер знака IToleranceParam.Sign."},
        "value": {"type": "string", "description": "Число в виде строки. Только это поле доступно для правки."},
        "base": {"type": "string", "description": "Одна буква базы или пустая строка."},
        "tip": {**POINT, "description": "Конец одной свободной ветви со стрелкой, BranchPos = 2."},
    },
    "example": {"id": "tol", "op": "tolerance", "position": [80, 80], "tip": [55, 80],
                "sign": 25, "value": "0,05", "base": "Г"},
    "evidence_fields": ["cells", "branches", "vertical", "base_point_pos", "prefix_sign", "suffix_sign",
                        "base_values", "base_signs"],
    "edit_fields": ["value"],
}}


def _value(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,12}(?:[.,][0-9]{1,12})?", value):
        raise CadError("invalid_tolerance", "Укажите числовую строку допуска, например 0,025.")
    return value


def normalize(kind, params, projection):
    sign, base = params.get("sign"), params.get("base", "")
    if (type(sign) is not int or sign not in TOOLS[kind]["parameters"]["sign"]["enum"]
            or not isinstance(base, str) or not re.fullmatch("[А-ЯA-Z]?", base)):
        raise CadError("invalid_tolerance", "Проверьте номер знака и букву базы.")
    result = {"position": projection.point(params.get("position"), "position"),
              "tip": projection.point(params.get("tip"), "tip"), "sign": sign,
              "base": base, "value": _value(params.get("value"))}
    if result["tip"] == result["position"]:
        raise CadError("invalid_tolerance", "Укажите разные точки рамки и стрелки.")
    cells = [f"@{sign}~", result["value"]]
    if base:
        cells.append(base)
    return result, {**result, "cells": [cells], "base_values": [base, ""], "base_signs": [0, 0],
                    "base_point_pos": 2, "vertical": False, "prefix_sign": 0, "suffix_sign": 0,
                    "branches": [{"points": [result["tip"]], "arrow_type": 1, "branch_pos": 2, "base_ref": None}]}


def prepare_value_edit(properties, patch):
    if set(patch) != {"value"}:
        raise CadError("unsupported_edit", "Для рамки допуска доступна только замена числовой строки.")
    cells = properties.get("cells")
    if (not cells or len(cells) != 1 or len(cells[0]) < 2 or properties.get("prefix_sign") != 0
            or properties.get("suffix_sign") != 0 or cells[0][1] != properties.get("value")):
        raise CadError("unsupported_edit", "Требуется однострочная рамка с простой числовой ячейкой.")
    _value(properties.get("value"))
    row = list(cells[0])
    row[1] = _value(patch["value"])
    return dict(patch), {**patch, "cells": [row]}


def read(kind, port, raw, view):
    result = native_composites.tolerance(port, raw, view)
    result["base"] = result["base_values"][0]
    if len(result["branches"]) == 1 and len(result["branches"][0]["points"]) == 1:
        result["tip"] = result["branches"][0]["points"][0]
    return result


def create(kind, port, view, params, bindings, *, collection_cache=None):
    from .native_drawing import creation_collection, reference, sdk_flag, temporary_view_matrix

    group = creation_collection(port, view, "ISymbols2DContainer", "Tolerances", collection_cache)
    obj = group.Add()
    with temporary_view_matrix(obj, True):
        settings = port.cast(obj, "IToleranceParam")
        leader = port.cast(obj, "IBranchs")
        settings.BasePointPos, settings.Vertical = 2, False
        settings.Sign, settings.Value = params["sign"], params["value"]
        settings.PrefixSign, settings.SuffixSign = 0, 0
        if params["base"]:
            settings.BaseValue1.Str = params["base"]
        leader.X0, leader.Y0 = params["position"]
        if not sdk_flag(leader.AddBranchByPoint(0, *params["tip"])):
            raise CadError("native_update_failed", "Не подтверждено создание ветви допуска.")
        obj.SetBranchPos(0, 2)
        obj.SetToleranceArrowType(0, 1)
        if not sdk_flag(obj.Update()):
            raise CadError("native_update_failed", "Не подтверждено создание рамки допуска.")
        return reference(obj)


def update(kind, port, view, raw, params, bindings):
    from .native_drawing import reference, sdk_flag

    if int(raw.DrawingObjectType) != 24 or set(params) != {"value"}:
        raise CadError("invalid_target", "Требуется рамка допуска и одно значение.")
    # On a reopened CDW, setting Value alone can leave the rendered cell unchanged.
    # Keep both projections alive through Update. The edit guard has confirmed
    # a plain number with no surrounding signs in this exact cell.
    settings = port.cast(raw, "IToleranceParam")
    value = _value(params["value"])
    settings.Value = value
    line = port.cast(settings.Table.Cell(0, 1).Text, "ITextLine")
    line.Str = value
    if not sdk_flag(raw.Update()):
        raise CadError("native_update_failed", "Не подтверждено обновление допуска.")
    return reference(raw)
