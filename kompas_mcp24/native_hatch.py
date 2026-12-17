"""Create an area hatch in a selected view, using only newly drawn numerical boundaries."""

import math

from .common import CadError
from .geometry import is_number, is_point, number


BOUNDARY_FIELDS = {"boundary_loops", "hatch_style", "raw_step", "raw_angle_deg",
                   "sheet_angle", "area_hatch", "hatch_base"}


def _valid_edge(edge):
    if not isinstance(edge, list) or not edge or not isinstance(edge[0], str):
        return False
    if edge[0] == "circle":
        return len(edge) == 3 and is_point(edge[1]) and is_number(edge[2]) and edge[2] > 0
    if edge[0] not in ("line", "arc") or len(edge) != (3 if edge[0] == "line" else 6):
        return False
    if not (is_point(edge[1]) and is_point(edge[2]) and edge[1] != edge[2]):
        return False
    return (edge[0] == "line" or
            (is_point(edge[3]) and is_number(edge[4]) and edge[4] > 0 and type(edge[5]) is bool and
             all(math.isclose(math.dist(pt, edge[3]), edge[4], abs_tol=1e-7, rel_tol=1e-12) for pt in edge[1:3])))


def normalize(params, projection):
    # The same ring format is produced by the independent IBoundariesObject reader.
    from .native_drawing import joined_loops

    if set(params) != BOUNDARY_FIELDS:
        raise CadError("invalid_hatch_parameters", "Числовые петли требуют только полного набора параметров области.",
                       {"required": sorted(BOUNDARY_FIELDS)})
    if params["area_hatch"] is not True or type(params["sheet_angle"]) is not bool:
        raise CadError("unsupported_hatch_type", "Для числовых границ поддерживается область с явным признаком листового угла.")
    style = params["hatch_style"]
    if type(style) is not int or not 0 <= style <= 14:
        raise CadError("unsupported_style", "Для числовых границ требуется системный стиль штриховки 0…14.")
    step = number(params["raw_step"], "raw_step")
    if step <= 0:
        raise CadError("invalid_hatch_parameters", "Шаг или масштаб штриховки должен быть положительным.")
    rings = params["boundary_loops"]
    if not isinstance(rings, list) or not rings:
        raise CadError("invalid_boundary", "Нужна хотя бы одна числовая замкнутая петля.")
    result = []
    for ring in rings:
        if not isinstance(ring, list) or not ring or not all(_valid_edge(edge) for edge in ring):
            raise CadError("invalid_boundary", "Нужны точные параметры отрезка, дуги или окружности.")
        edges = []
        for edge in ring:
            kind = edge[0]
            a = projection.point(edge[1], "boundary point")
            if kind == "circle":
                edges.append([kind, a, projection.length(edge[2], "radius")])
                continue
            b = projection.point(edge[2], "boundary point")
            reverse = b < a
            coords = [kind, b, a] if reverse else [kind, a, b]
            if kind == "arc":
                coords.extend([projection.point(edge[3], "arc center"), projection.length(edge[4], "radius"),
                               not edge[5] if reverse else edge[5]])
            edges.append(coords)
        try:
            joined = joined_loops(edges)
        except ValueError as exc:
            raise CadError("invalid_boundary", str(exc)) from exc
        if len(joined) != 1 or joined[0] in result:
            raise CadError("invalid_boundary", "В каждой петле нужен один отдельный замкнутый контур.")
        result.append(joined[0])
    return {**params, "boundary_loops": sorted(result), "hatch_base": projection.point(params["hatch_base"], "hatch_base"),
            "raw_step": step, "raw_angle_deg": number(params["raw_angle_deg"], "raw_angle_deg")}


def _edge_matches(a, b, tolerance):
    if not (_valid_edge(a) and _valid_edge(b)) or a[0] != b[0]:
        return False
    if a[0] == "circle":
        return math.dist(a[1], b[1]) <= tolerance and abs(a[2] - b[2]) <= tolerance
    forward = math.dist(a[1], b[1]) <= tolerance and math.dist(a[2], b[2]) <= tolerance
    backward = math.dist(a[1], b[2]) <= tolerance and math.dist(a[2], b[1]) <= tolerance
    if a[0] == "line":
        return forward or backward
    return ((forward if a[5] == b[5] else backward)
            and math.dist(a[3], b[3]) <= tolerance and abs(a[4] - b[4]) <= tolerance)


def _match_all(left, right, match):
    """Sorted rings normally match in one pass. Rounding can reorder equal-coordinate edges."""
    if not isinstance(left, list) or not isinstance(right, list) or not left or len(left) != len(right):
        return False
    if all(match(a, b) for a, b in zip(left, right)):
        return True
    # A bijection prevents two similar observed edges from satisfying one expected edge twice.
    choices = [[index for index, b in enumerate(right) if match(a, b)] for a in left]
    owners = {}

    def assign(index, seen):
        for target in choices[index]:
            if target in seen:
                continue
            seen.add(target)
            if target not in owners or assign(owners[target], seen):
                owners[target] = index
                return True
        return False

    return all(assign(index, set()) for index in sorted(range(len(left)), key=lambda i: len(choices[i])))


def boundaries_match(left, right, tolerance):
    if tolerance < 0:
        return False
    return _match_all(left, right, lambda a, b: _match_all(a, b, lambda x, y: _edge_matches(x, y, tolerance)))


def dispatch_array(items):
    import pythoncom
    from win32com.client import VARIANT
    return VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, items)


def _new(port, container, collection, interface, owned=None):
    raw = getattr(container, collection).Add()
    drawing = port.cast(raw, "IDrawingObject")
    if owned is not None:
        owned.append(drawing)
    drawing.DrawingObjectParamType = -7
    if int(drawing.DrawingObjectParamType) != -7:
        raise CadError("coordinate_frame_unavailable", "Не подтверждена система координат нового объекта.")
    return port.cast(raw, interface), drawing


def _helper(port, container, edge, owned):
    collection, interface = {"circle": ("Circles", "ICircle"), "line": ("LineSegments", "ILineSegment"),
                             "arc": ("Arcs", "IArc")}[edge[0]]
    obj, drawing = _new(port, container, collection, interface, owned)
    obj.Style = 1
    if edge[0] != "circle":
        obj.X1, obj.Y1 = edge[1]
        obj.X2, obj.Y2 = edge[2]
    if edge[0] == "circle":
        obj.Xc, obj.Yc = edge[1]
        obj.Radius = edge[2]
    elif edge[0] == "arc":
        # SDK arcvar1: centre, exact endpoints, radius, clockwise direction.
        obj.Xc, obj.Yc = edge[3]
        obj.Radius = edge[4]
        obj.Direction = not edge[5]
    if not drawing.Update():
        raise CadError("native_update_failed", "Не подтверждено создание собственной граничной кривой.")


def create(port, view, params):
    from .native_drawing import reference

    container = port.cast(view, "IDrawingContainer")
    owned = []
    update_started = False
    try:
        for ring in params["boundary_loops"]:
            for edge in ring:
                _helper(port, container, edge, owned)
        hatch, drawing = _new(port, container, "Hatches", "IHatch")
        settings = port.cast(hatch, "IHatchParam")
        settings.HatchType, settings.Style = True, params["hatch_style"]
        settings.IsSheetAngle, settings.HatchAngle = params["sheet_angle"], params["raw_angle_deg"]
        settings.Step = params["raw_step"]
        hatch.X, hatch.Y = params["hatch_base"]
        borders = port.cast(hatch, "IBoundariesObject")
        # The SAFEARRAY contains only this call's new target-view curves. No lookup by coincidence.
        if not borders.AddBoundaries(dispatch_array(owned), True):
            raise CadError("native_update_failed", "КОМПАС отклонил передачу числовых границ штриховке.")
        update_started = True
        if not drawing.Update():
            raise CadError("native_update_failed", "КОМПАС не подтвердил создание штриховки.")
        return reference(drawing)
    except Exception as failure:
        unresolved = 0
        for helper in reversed(owned):
            try:
                if helper.Valid and not helper.Delete():
                    unresolved += 1
            except Exception:
                unresolved += 1
        if unresolved or update_started:
            raise CadError("native_update_failed", "После сбоя требуется сверить новые объекты в целевом виде.",
                           {"write_status": "unknown", "hatch_update_started": update_started,
                            "unconfirmed_helpers": unresolved}) from failure
        raise
