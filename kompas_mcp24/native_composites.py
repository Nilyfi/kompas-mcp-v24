"""View-scoped API7 readback for tolerance frames and nested macro geometry."""

from .common import digest
from . import native_drawing as drawing, tool_registry


def _count(value, minimum=0):
    if type(value) is not int or not minimum <= value <= 10000:
        raise ValueError("Недостоверный размер коллекции SDK.")
    return value


def _text(value):
    if not isinstance(value, str):
        raise ValueError("Не прочитан текст SDK.")
    return value


def _cell(port, table, row, col):
    cell = table.Cell(row, col)
    # ITableCell.Text returns IKompasAPIObject. In a tolerance it is one ITextLine,
    # whose Str includes KOMPAS markup for the sign and the prefix.
    line = port.cast(cell.Text, "ITextLine")
    return _text(line.Str)


def _branches(leader, tolerance):
    branches = []
    for i in range(_count(leader.BranchCount)):
        values = leader.BranchPoints(i)
        if not isinstance(values, (tuple, list)) or len(values) != 2 * _count(leader.BranchPointsCount(i), 1):
            raise ValueError("Не прочитаны все точки ветви допуска.")
        points = [[drawing.number(x), drawing.number(y)] for x, y in zip(values[::2], values[1::2])]
        base = leader.GetBaseObject(i)
        branches.append({"points": points, "branch_pos": int(tolerance.BranchPos(i)),
                         "arrow_type": int(tolerance.ToleranceArrowType(i)),
                         "base_ref": drawing.reference(base) if base is not None else None})
    return branches


def tolerance(port, raw, view):
    obj = port.cast(raw, "ITolerance")
    param = port.cast(raw, "IToleranceParam")
    leader = port.cast(raw, "IBranchs")
    table = param.Table
    rows, cols = _count(table.RowsCount, 1), _count(table.ColumnsCount, 1)
    if rows * cols > 4096:
        raise ValueError("Превышен предел числа ячеек рамки допуска.")
    result = {"position": drawing.point(leader, "X0", "Y0"), "vertical": drawing.sdk_flag(param.Vertical),
              "base_point_pos": int(param.BasePointPos), "sign": int(param.Sign), "value": _text(param.Value),
              "prefix_sign": int(param.PrefixSign), "suffix_sign": int(param.SuffixSign),
              "base_values": [_text(param.BaseValue1.Str), _text(param.BaseValue2.Str)],
              "base_signs": [int(param.BaseSign1), int(param.BaseSign2)],
              "branches": _branches(leader, obj),
              "cells": [[_cell(port, table, i, j) for j in range(cols)] for i in range(rows)]}
    if any(_count(obj.AdditionalSignsCount(i)) for i in range(rows)):
        result["_warnings"] = {"additional_signs": "У допуска есть дополнительные знаки. Проверьте их в КОМПАСе."}
    return result


def _params_digest(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        import hashlib
        return hashlib.sha256(value).hexdigest()
    return digest(value)


def macro(port, raw, view, read_only, restore_matrix, *, parents=()):
    ref = drawing.reference(raw)
    if ref in parents or len(parents) >= 8:
        raise ValueError("Цикл или превышение глубины вложенности макроэлементов.")
    obj = port.cast(raw, "IMacroObject")
    ok, x, y, angle, mirrored = obj.GetPlacement()
    if not drawing.sdk_flag(ok):
        raise ValueError("Не подтверждена система координат макроэлемента.")
    result = {"name": _text(obj.Name), "library": _text(obj.LibraryName), "command": int(obj.Command),
              "origin": [drawing.number(x), drawing.number(y)], "angle_deg": drawing.number(angle),
              "mirrored": drawing.sdk_flag(mirrored), "use_placement": drawing.sdk_flag(obj.UsePlacement),
              "parameters_sha256": _params_digest(obj.UserParams), "members": {}}
    warnings = {}
    members = result["members"]
    for item in drawing.all_objects(port.cast(obj, "IDrawingContainer")):
        child = port.cast(item, "IDrawingObject")
        key = drawing.reference(child)
        if key in members or key in (*parents, ref):
            raise ValueError("Повторяющаяся ссылка внутри макроэлемента.")
        code = int(child.DrawingObjectType)
        props = {"type_number": code, "layer": int(child.LayerNumber)}
        members[key] = props
        try:
            with drawing.temporary_view_matrix(child, restore_matrix):
                if not read_only:
                    child.DrawingObjectParamType = -7
                if not drawing.view_coordinates(int(child.DrawingObjectParamType), view):
                    raise ValueError("Матрица координат элемента не подтверждена.")
                if code in drawing.TYPES:
                    observed = drawing.properties(port, child, code, view,
                        lambda field, reason: warnings.update({f"{key}.{field}": reason}),
                        read_only=read_only, restore_matrix=restore_matrix)
                elif code in tool_registry.type_names():
                    kind = tool_registry.type_names()[code]
                    props["native_type"] = kind
                    observed = tool_registry.operations()[kind][0].read(kind, port, child, view)
                elif code in READERS:
                    kind, reader = READERS[code]
                    props["native_type"] = kind
                    options = {"parents": (*parents, ref)} if code == 27 else {}
                    observed = reader(port, child, view, read_only, restore_matrix, **options)
                else:
                    raise ValueError(f"Неподдерживаемый тип {code} в макроэлементе.")
                for field, reason in observed.pop("_warnings", {}).items():
                    warnings[f"{key}.{field}"] = reason
                props.update(observed)
        except Exception as exc:
            warnings[key] = str(exc)
    if not members:
        warnings["members"] = "Не прочитан состав макроэлемента."
    if warnings:
        result["_warnings"] = warnings
    return result


READERS = {27: ("macro", macro)}
