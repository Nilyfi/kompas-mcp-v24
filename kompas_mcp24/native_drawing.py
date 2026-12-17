"""View-local API7 readers and writers for the v24 trial.

Collection traversal and dimension creation adapt drawing.py in noki1928/kompas-mcp
at 9ebbd007c9691299817c2bb185ffb02e6e47e8c4 (MIT, see THIRD_PARTY_NOTICES.txt).
Interface names and numeric types follow the ASCON v24 SDK, notably objtypes.html,
arcvar2.html, kscentremarkerenum.html and idrawingobject_drawingobjectparamtype.html.
"""

from __future__ import annotations

import math
from collections import defaultdict
from contextlib import ExitStack, contextmanager

from .capabilities import PROPERTIES
from . import dimension_label
from .common import CadError
from . import native_hatch
from . import tool_registry
from .detail_geometry import (correct_linear_manual_position, free_center_lengths, put_free_center,
                              put_radial_shelf, read_dimension_heads, read_dimension_layout,
                              write_dimension_heads, write_dimension_layout)
from .geometry import dimension_line_offset


# SDK ksCurveStyleEnum. Document-specific style numbers stay identifiable as numbers.
STYLES = {1: "Основная", 2: "Тонкая", 3: "Осевая", 4: "Штриховая", 5: "Для линии обрыва",
          6: "Вспомогательная", 7: "Утолщенная", 8: "Пунктир 2", 9: "Штриховая основная",
          10: "Осевая основная", 11: "Тонкая для штриховки"}

# The SDK does not derive names by singularizing collection names (especially IHatch).
TYPES = {
    1: ("line", "IDrawingContainer", "LineSegments", "ILineSegment"),
    2: ("circle", "IDrawingContainer", "Circles", "ICircle"),
    3: ("arc", "IDrawingContainer", "Arcs", "IArc"),
    7: ("hatch", "IDrawingContainer", "Hatches", "IHatch"),
    80: ("spline", "IDrawingContainer", "NurbsesByPoints", "INurbsByPoints"),
    42: ("center_mark", "ISymbols2DContainer", "CentreMarkers", "ICentreMarker"),
    21: ("position_leader", "ISymbols2DContainer", "Leaders", "IPositionLeader"),
    9: ("dimension", "ISymbols2DContainer", "LineDimensions", "ILineDimension"),
    14: ("dimension", "ISymbols2DContainer", "RadialDimensions", "IRadialDimension"),
    13: ("dimension", "ISymbols2DContainer", "DiametralDimensions", "IDiametralDimension"),
}
CODE = {kind: code for code, (kind, *_) in TYPES.items() if kind != "dimension"}
DIMENSIONS = {"linear": 9, "radial": 14, "diametral": 13}
ORIENTATIONS = {"aligned": 0, "horizontal": 1, "vertical": 2}


def capabilities():
    result = {}
    for op, fields in PROPERTIES.items():
        result[op] = {"writers": ["api", "ui"], "status": "documented",
                      "readers": {field: ["api", "ui_properties"] for field in fields}}
    from .native_corrections import SPECS

    result.update(tool_registry.capabilities())
    for kind, spec in SPECS.items():
        result[kind].update(edit=True, edit_fields=sorted(spec["parameters"].keys() - {"kind"}))
    for kind in ("line", "circle", "arc", "spline"):
        result[kind]["api_styles"] = list(STYLES.values())
    for field in ("target", "tip_in_target"):
        result["position_leader"]["readers"][field] = ["ui_properties"]
    hatch = result["hatch"]
    hatch["writers"] = ["ui"]
    hatch["variants"] = {"boundary_loops": {"writers": ["api"], "status": "documented",
                         "readers": {key: ["api"] for key in sorted(native_hatch.BOUNDARY_FIELDS)}}}
    for field in ("outer", "islands", "material_probes"):
        hatch["readers"][field] = ["ui_properties"]
    hatch["verification"] = ("Повторно выбрать штриховку, прочитать внешнюю границу и каждый остров, "
                             "сверить внутренние точки по замкнутым петлям.")
    # The API exposes an angle and text placement options for a diameter, without a
    # directly readable independent pair of precise text/placement coordinates.
    result["dimension"]["variants"] = {
        "diametral": {"writers": ["ui"], "readers": {"position": ["ui_properties"]}},
    }
    return result


def number(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError("Ожидается конечное число.")
    return value


def reference(obj):
    value = obj.Reference  # One COM call and one consistent observation.
    if type(value) is not int or value <= 0:
        raise ValueError("Не получена ссылка на объект.")
    return str(value)


def point(obj, x, y):
    return [number(getattr(obj, x)), number(getattr(obj, y))]


def safe_array(value):
    if value is None:
        return ()
    return value if isinstance(value, (tuple, list)) else (value,)


def all_objects(container):
    # Filter ksAllObj. Automation can return one dispatch or a SAFEARRAY.
    try:
        read = container.Objects
    except AttributeError:
        read = container.GetObjects
    return safe_array(read(0))


def named_style(style):
    for key, label in STYLES.items():
        if str(style).casefold() == label.casefold():
            return key
    raise CadError("unsupported_style", "Для стиля не задано соответствие SDK v24.", {"style": style})


def warn(warnings, view, collection, message, **details):
    warnings.append({"view": view, "collection": collection, "message": message, **details})


def axes_from_marker(obj):
    sign, angle = int(obj.SignType), number(obj.Angle) % 180
    if sign == 0:  # a small crosshair is not a pair of drawing axes
        return []
    quadrant = round(angle / 90)
    if sign not in (1, 2) or not math.isclose(angle, quadrant * 90, abs_tol=1e-6):
        return []
    if sign == 2:
        return ["horizontal", "vertical"]
    return ["horizontal" if quadrant % 2 == 0 else "vertical"]


def spline_points(obj):
    values = []
    count = int(obj.PointsCount)
    if count < 2 or count > 100000:
        raise ValueError("Не удалось подтвердить число узлов сплайна.")
    for idx in range(count):
        row = obj.GetPointParam(idx)
        if not isinstance(row, tuple) or len(row) != 7 or row[0] is not True:
            raise ValueError("Не прочитаны узлы интерполяционного сплайна.")
        values.append([number(row[1]), number(row[2])])
    return values


def view_coordinates(mode, view):
    if mode == -7:  # ksViewAllParam
        return True
    # ksSheetAllParam agrees with view coordinates only for the identity transform.
    return (mode == -2 and point(view, "X", "Y") == [0., 0.] and
            number(view.Scale) == 1. and number(view.Angle) % 360. == 0.)


def sdk_flag(value):
    if type(value) not in (bool, int) or value not in (0, 1, -1):
        raise ValueError("Не прочитано логическое значение SDK.")
    return bool(value)


def boundary_edge(port, drawing, view, read_only, directed):
    """Read a temporary curve in view coordinates without borrowing its Reference."""
    code = int(drawing.DrawingObjectType)
    if code not in (1, 2, 3):
        raise ValueError(f"Не поддерживается геометрия границы типа {code}.")
    if not read_only:
        drawing.DrawingObjectParamType = -7
    if not view_coordinates(int(drawing.DrawingObjectParamType), view):
        raise ValueError("Не подтверждена система координат копии границы.")
    curve = port.cast(drawing, TYPES[code][3])

    def xy(x, y):
        # Signed zero represents the same point in either traversal.
        return [v or 0. for v in point(curve, x, y)]

    if code in (2, 3):
        center, radius = xy("Xc", "Yc"), number(curve.Radius)
        if radius <= 0:
            raise ValueError("Радиус границы должен быть положительным.")
        if code == 2:
            return ["circle", center, radius]
    start, end = xy("X1", "Y1"), xy("X2", "Y2")
    if start == end:
        raise ValueError("Концы отрезка или дуги границы совпадают.")
    reverse = not directed and start > end
    if reverse:
        start, end = end, start
    if code == 1:
        return ["line", start, end]
    if not all(math.isclose(math.dist(center, p), radius, abs_tol=1e-7, rel_tol=1e-12)
               for p in (start, end)):
        raise ValueError("Концы дуги границы не согласуются с центром и радиусом.")
    ccw = not sdk_flag(curve.Direction)
    return ["arc", start, end, center, radius, not ccw if reverse else ccw]


def joined_loops(edges):
    """Group a flat SDK array only when every line/arc end has exactly one mate."""
    loops = [[edge] for edge in edges if edge[0] == "circle"]
    segments = [edge for edge in edges if edge[0] != "circle"]
    # The tolerance is only for joining endpoints. The signature retains every coordinate.
    tolerance = 1e-7
    bins, mates = defaultdict(list), {}
    for index, edge in enumerate(segments):
        for side, pt in enumerate(edge[1:3]):
            end = (index, side)
            x, y = (math.floor(c / tolerance) for c in pt)
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for other, other_pt in bins.get((x + dx, y + dy), ()):
                        if math.dist(pt, other_pt) <= tolerance:
                            if other[0] == index or other in mates or end in mates:
                                raise ValueError("Соединение сегментов границы неоднозначно.")
                            mates[other], mates[end] = end, other
            bins[x, y].append((end, pt))
    if len(mates) != 2 * len(segments):
        raise ValueError("Не все сегменты границы образуют замкнутые петли.")
    visited = set()
    for first in range(len(segments)):
        if first in visited:
            continue
        index, side = first, 0
        ring = []
        while index not in visited:
            visited.add(index)
            ring.append(segments[index])
            index, entry_side = mates[index, side]
            side = 1 - entry_side
        if len(ring) == 2 and all(e[0] == "line" for e in ring):
            raise ValueError("Два совпадающих отрезка не ограничивают область.")
        loops.append(sorted(ring))
    return loops


@contextmanager
def temporary_view_matrix(obj, enabled):
    """Scope the SDK's coordinate getter matrix to a single object. No Update."""
    if not enabled:
        yield
        return
    previous = int(obj.DrawingObjectParamType)
    if previous == -7:
        yield
        return
    try:
        obj.DrawingObjectParamType = -7  # ksViewAllParam
        if int(obj.DrawingObjectParamType) != -7:
            raise ValueError("Не подтверждена матрица чтения координат вида.")
        yield
    finally:
        current = int(obj.DrawingObjectParamType)
        if current == -7:
            obj.DrawingObjectParamType = previous
        if int(obj.DrawingObjectParamType) != previous:
            raise ValueError("Матрица чтения объекта изменилась во время осмотра.")


def hatch_boundaries(port, obj, view, read_only, directed, restore_matrix=False):
    # SDK IBoundariesObject.Boundaries is a SAFEARRAY of copies. For a
    # ksDrContour, IContour.TmpObjects is the array of its temporary segments.
    boundaries = safe_array(port.cast(obj, "IBoundariesObject").Boundaries)
    if not boundaries:
        raise ValueError("SDK не вернул геометрию границ штриховки.")
    def read_edge(edge):
        with temporary_view_matrix(edge, restore_matrix):
            return boundary_edge(port, edge, view, read_only, directed)
    loose, loops = [], []
    for item in boundaries:
        drawing = port.cast(item, "IDrawingObject")
        if int(drawing.DrawingObjectType) == 26:
            contour = port.cast(drawing, "IContour")
            pieces = safe_array(contour.TmpObjects)
            if not sdk_flag(contour.Closed) or not pieces or len(pieces) != int(contour.Count):
                raise ValueError("Не прочитан целиком замкнутый контур штриховки.")
            ring = joined_loops([read_edge(port.cast(piece, "IDrawingObject")) for piece in pieces])
            if len(ring) != 1:
                raise ValueError("Сегменты одного контура не образуют единую петлю.")
            loops.extend(ring)
        else:
            loose.append(read_edge(drawing))
    return sorted(loops + joined_loops(loose))


def properties(port, obj, type_number, view, warn_property, *, read_only=False, restore_matrix=False):
    kind, _, _, interface = TYPES[type_number]
    result = {"native_type": kind}
    drawing = port.cast(obj, "IDrawingObject")
    obj = port.cast(drawing, interface)
    # SDK ksViewAllParam. This selects the coordinate system of this Automation
    # interface only. It does not update the drawing, activate a view or a window.
    if not read_only:
        drawing.DrawingObjectParamType = -7
    mode = int(drawing.DrawingObjectParamType)
    if mode != -7 and not read_only:
        raise ValueError("Не подтверждена система координат вида.")

    def put(name, reader):
        try:
            result[name] = reader()
        except Exception as exc:
            warn_property(name, str(exc))

    def xy(name, x, y):
        put(name, lambda: point(obj, x, y))

    def put_base_object():
        try:
            base = obj.BaseObject
            if base is None:
                result["has_base_object"] = False
            else:
                result["target"] = reference(base)
        except Exception as exc:
            warn_property("target", str(exc))

    put("layer", lambda: int(drawing.LayerNumber))
    if kind in ("line", "circle", "arc", "spline"):
        def style_name():
            # API7 Automation v24 exposes Style on each concrete curve; the
            # base IDrawingObject dispatch has no such property.
            value = int(obj.Style)
            return STYLES.get(value, value)
        put("style", style_name)
    if kind in ("line", "arc") or type_number == 9:
        xy("start", "X1", "Y1")
        xy("end", "X2", "Y2")
    if kind in ("circle", "arc") or type_number in (13, 14):
        xy("center", "Xc", "Yc")
        put("radius", lambda: number(obj.Radius))
    if kind == "arc":
        # SDK IArc.Direction TRUE = clockwise. The third construction point
        # may be any point on that sweep, not necessarily the angular midpoint.
        put("ccw", lambda: not obj.Direction)
        keys = ("start", "end", "center", "radius", "ccw")
        if all(k in result for k in keys):
            result["through"] = {key: result[key] for key in keys}
    elif kind == "spline":
        put("points", lambda: spline_points(obj))
    elif kind == "center_mark":
        result["native_center_mark_or_circle_axes"] = True
        put_base_object()
        if result.get("has_base_object") is False and view_coordinates(mode, view):
            put("semi_axis_lengths", lambda: free_center_lengths(obj, view))
        xy("center", "X", "Y")
        put("axes", lambda: axes_from_marker(obj))
        put("angle_deg", lambda: number(obj.Angle))
        put("sign_type", lambda: int(obj.SignType))
    elif kind == "hatch":
        params = port.cast(obj, "IHatchParam")
        put("hatch_style", lambda: int(params.Style))
        put("raw_step", lambda: number(params.Step))
        put("raw_angle_deg", lambda: number(params.HatchAngle))
        put("sheet_angle", lambda: sdk_flag(params.IsSheetAngle))
        put("area_hatch", lambda: sdk_flag(params.HatchType))
        xy("hatch_base", "X", "Y")
        if result.get("area_hatch") is False:
            put("band_width", lambda: number(params.Width))
            put("band_side", lambda: sdk_flag(obj.Side))
        # A band has a side relative to its boundary. Keep the segment directions for bands.
        put("boundary_loops", lambda: hatch_boundaries(port, obj, view, read_only,
                                                      directed=result.get("area_hatch") is not True,
                                                      restore_matrix=restore_matrix))
        # Depending on material Step can represent a scale. Do not turn that
        # unitless value into millimetres, or guess a rotated view's angle frame.
        if result.get("hatch_style") == 0 and math.isclose(number(view.Scale), 1):
            if "raw_step" in result:
                result["spacing_mm"] = result["raw_step"]
        if result.get("sheet_angle") and math.isclose(number(view.Angle) % 360, 0, abs_tol=1e-8):
            if "raw_angle_deg" in result:
                result["angle_deg"] = result["raw_angle_deg"]
    elif kind == "position_leader":
        leader = port.cast(obj, "IBranchs")
        put("shelf", lambda: point(leader, "X0", "Y0"))
        if int(leader.BranchCount) == 1:
            # BranchX/BranchY are indexed Automation properties exposed by
            # makepy as callable getters. X0/Y0 denote the start of the shelf.
            put("tip", lambda: [number(leader.BranchX(0)), number(leader.BranchY(0))])
        else:
            warn_property("tip", "Для единственной точки указания требуется ровно одно ответвление.")
        put("text", lambda: str(obj.Positions.Str))
    elif kind == "dimension":
        result["kind"] = {9: "linear", 13: "diametral", 14: "radial"}[type_number]
        text = port.cast(obj, "IDimensionText")
        put("nominal_value", lambda: number(text.NominalValue))
        put("dimension_label", lambda: dimension_label.read(text))
        if hasattr(text, "ToleranceOn"):
            put("dimension_format", lambda: dimension_label.read_format(text))
        if type_number in (9, 14):
            options = port.cast(obj, "IDimensionParams")
            put("dimension_layout", lambda: read_dimension_layout(options))
        if type_number == 9:
            xy("position", "X3", "Y3")
            put("orientation", lambda: {v: k for k, v in ORIENTATIONS.items()}[int(obj.Orientation)])
            read_dimension_heads(lambda: options, put)
            if view_coordinates(mode, view) and all(k in result for k in ("start", "end", "position", "orientation")):
                put("line_offset_mm", lambda: dimension_line_offset(result["start"], result["end"], result["position"],
                                                                    result["orientation"]))
        else:
            put_base_object()
            put("angle_deg", lambda: number(obj.Angle))
            if type_number == 14:
                xy("position", "ShelfX", "ShelfY")
    if read_only and not view_coordinates(mode, view):
        # Generic Automation may default to the current LCS. Inspection must not
        # set even a coordinate-mode property in the owner's running application.
        fields = ("center", "start", "end", "through", "radius", "ccw", "angle_deg", "spacing_mm",
                  "position", "points", "shelf", "tip", "axes", "orientation", "hatch_base", "band_width")
        result["raw_coordinates"] = {k: result.pop(k) for k in fields if k in result}
        result["native_coordinate_mode"] = mode
        warn_property("frame", "Прочитаны исходные числа API. Привязка к координатам вида не подтверждена.")
    return result


def inventory(port, view, name, *, read_only=False, restore_matrix=False):
    from .native_composites import READERS

    rows, warnings, collections = {}, [], {}
    origin_markers = {}
    complete = True
    unreadable_geometry = set()

    def record(item):
        obj = port.cast(item, "IDrawingObject")
        ref = reference(obj)
        if ref in rows:
            return ref
        try:
            number_type = int(obj.DrawingObjectType)
        except Exception as exc:
            rows[ref] = {"view": name, "properties": {"native_type": "unknown"}}
            warn(warnings, name, "Objects", str(exc), property="native_type", object_ref=ref)
            unreadable_geometry.add(ref)
            return ref
        props = {"native_type": f"drawing_type_{number_type}", "type_number": number_type}
        collection = "Objects"
        if number_type in TYPES:
            kind, _, collection, _ = TYPES[number_type]
            props["native_type"] = kind
            try:
                def issue(key, message):
                    warn(warnings, name, collection, message, property=key, object_ref=ref)
                    if key != "dimension_label":
                        unreadable_geometry.add(ref)
                with temporary_view_matrix(obj, restore_matrix):
                    props.update(properties(port, obj, number_type, view, issue, read_only=read_only,
                                            restore_matrix=restore_matrix))
                if kind == "hatch" and "boundary_loops" in props:
                    # Non-associative boundaries may exactly coincide with unrelated source
                    # geometry. Only a separate property observation can identify source refs.
                    warn(warnings, name, collection, "Геометрия границ прочитана. Исходные контуры "
                         "и их назначение проверяются при повторном выборе штриховки.",
                         property="outer/islands", object_ref=ref, severity="info")
            except Exception as exc:
                warn(warnings, name, collection, str(exc), object_ref=ref)
                unreadable_geometry.add(ref)
        elif number_type in tool_registry.type_names() or number_type in READERS:
            kind = (READERS[number_type][0] if number_type in READERS else tool_registry.type_names()[number_type])
            props["native_type"] = kind
            try:
                with temporary_view_matrix(obj, restore_matrix):
                    if not read_only:
                        obj.DrawingObjectParamType = -7
                    local = view_coordinates(int(obj.DrawingObjectParamType), view)
                    if number_type in READERS:
                        observed = READERS[number_type][1](port, obj, view, read_only, restore_matrix)
                    else:
                        observed = dict(tool_registry.operations()[kind][0].read(kind, port, obj, view))
                    problems = observed.pop("_warnings", {})
                    for field, reason in problems.items():
                        warn(warnings, name, collection, str(reason), object_ref=ref, property=field)
                    if problems:
                        unreadable_geometry.add(ref)
                    if not local:
                        props["raw_coordinates"] = observed
                        raise ValueError("Координатная система чтения объекта не подтверждена.")
                    props.update(observed)
                    props["layer"] = int(obj.LayerNumber)
            except Exception as exc:
                warn(warnings, name, collection, str(exc), object_ref=ref, type_number=number_type)
                unreadable_geometry.add(ref)
        elif number_type == 89:  # ksDrCsPoint has no documented IPoint coordinates.
            props["native_type"] = "coordinate_system_origin"
            origin_markers[ref] = obj
        else:
            unreadable_geometry.add(ref)
            try:
                props["layer"] = int(obj.LayerNumber)
            except Exception as exc:
                warn(warnings, name, collection, str(exc), property="layer", object_ref=ref)
            warn(warnings, name, collection, "Прочитан тип объекта, его геометрия требует осмотра.",
                 object_ref=ref, type_number=number_type)
        rows[ref] = {"view": name, "properties": props}
        if number_type in tool_registry.type_names():
            # IDrawingObject1.Id can survive a save/reopen while Reference is local to one opening.
            # Some interfaces lack it. Unique observed geometry still provides a fallback.
            try:
                object_id = port.cast(obj, "IDrawingObject1").Id
                if type(object_id) is int and object_id > 0:
                    rows[ref]["stable_id"] = str(object_id)
            except Exception:
                pass
        return ref

    # Checking the general collection keeps foreign objects visible, including
    # kinds not represented in the specialized collections below.
    all_refs = set()
    try:
        container = port.cast(view, "IDrawingContainer")
        for item in all_objects(container):
            ref = record(item)
            if ref in all_refs:
                raise ValueError("Повторяющаяся ссылка в общей коллекции.")
            all_refs.add(ref)
        if len(all_refs) != int(view.ObjectCount):
            raise ValueError("Количество элементов отличается от IView.ObjectCount.")
    except Exception as exc:
        warn(warnings, name, "Objects", str(exc))
        complete = False

    containers = {}
    for _, interface, attribute, _ in TYPES.values():
        state = {"status": "unreadable", "read": 0}
        collections[attribute] = state
        try:
            if interface not in containers:
                containers[interface] = port.cast(view, interface)
            seq = getattr(containers[interface], attribute)
            count = int(seq.Count)
            state.update(count=count, status="partial")
            typed_complete = True
            typed_refs = set()
            if count < 0:
                raise ValueError("Отрицательное количество объектов.")
            for idx in range(count):
                ref = record(seq.Item(idx))
                if ref in typed_refs:
                    raise ValueError("Повторяющаяся ссылка в типизированной коллекции.")
                typed_refs.add(ref)
                state["read"] += 1
                if ref in unreadable_geometry:
                    typed_complete = False
                if ref not in all_refs:
                    complete = False
                    warn(warnings, name, attribute, "Объект отсутствует в общей коллекции.", object_ref=ref)
            if typed_complete:
                state["status"] = "empty" if count == 0 else "read"
        except Exception as exc:
            warn(warnings, name, attribute, str(exc), read=state["read"])
            complete = False
    # v24 returns this built-in marker from Objects(ksAllObj), but not from Objects(ksDrCsPoint).
    for ref, obj in origin_markers.items():
        try:
            view_ref = reference(view)
            geometry = port.cast(view, "IView1")
            if (not complete or len(origin_markers) != 1 or reference(obj.Parent) != view_ref
                    or int(geometry.LocalCoordinateSystems2D.Count) != 0):
                raise ValueError("Не установлено однозначное начало системы координат вида.")
            success, x, y = geometry.TransformPointToSheet(0., 0.)
            if not sdk_flag(success):
                raise ValueError("КОМПАС не подтвердил преобразование начала СК в координаты листа.")
            rows[ref]["properties"].update(layer=int(obj.LayerNumber), view_ref=view_ref, position=[0., 0.],
                                            sheet_position_mm=[number(x), number(y)])
        except Exception as exc:
            warn(warnings, name, "Objects", str(exc), object_ref=ref, type_number=89)
            unreadable_geometry.add(ref)
    return rows, warnings, collections, complete, unreadable_geometry


def bound_object(port, view, bindings, target, allowed_types):
    ref = bindings.get(target)
    for item in all_objects(port.cast(view, "IDrawingContainer")):
        generic = port.cast(item, "IDrawingObject")
        if reference(generic) == ref and int(generic.DrawingObjectType) in allowed_types:
            return generic
    raise CadError("missing_binding", "В выбранном виде не найдена опорная кривая нужного типа.", {"target": target})


@contextmanager
def edit_preflight():
    try:
        yield
    except CadError as exc:
        raise CadError(exc.code, str(exc), {**exc.details, "phase": "before_write",
                                            "write_status": "not_applied"}) from exc
    except Exception as exc:
        raise CadError("edit_preflight_failed", str(exc), {"phase": "before_write",
                                                            "write_status": "not_applied"}) from exc


def require_edit_scope(raw_snapshot, descriptor, expected_scope):
    from .common import digest
    from .workflow_observations import normalize_snapshot, scope

    snapshot = normalize_snapshot(raw_snapshot, descriptor, "api")
    if digest(scope(snapshot)) != expected_scope:
        raise CadError("stale_revision", "Чертёж изменился перед правкой в CAD.")
    return snapshot


def edit_entity(port, view, ref, op, bindings, guard, observed):
    kind = op["op"]
    with ExitStack() as matrix:
        with edit_preflight():
            entry = tool_registry.edit_entry(kind)
            if not entry or not callable(getattr(entry[0], "update", None)):
                raise CadError("unsupported_edit", "Для операции не объявлена нативная правка.")
            provider, spec = entry
            objects = (port.cast(item, "IDrawingObject")
                       for item in all_objects(port.cast(view, "IDrawingContainer")))
            matches = [obj for obj in objects if reference(obj) == ref]
            if len(matches) != 1 or int(matches[0].DrawingObjectType) != spec["type_number"]:
                raise CadError("invalid_target", "Ссылка больше не указывает на единственный объект нужного типа.")
            raw, = matches
            matrix.enter_context(temporary_view_matrix(raw, True))
            if observed and observed.get("stable_id") is not None:
                current_id = port.cast(raw, "IDrawingObject1").Id
                if type(current_id) is not int or str(current_id) != observed["stable_id"]:
                    raise CadError("stale_revision", "Изменился идентификатор объекта перед правкой.")
            current = dict(provider.read(kind, port, raw, view))
            if current.pop("_warnings", None):
                raise CadError("scope_unobservable", "Не все свойства объекта прочитаны перед правкой.")
            current.update(native_type=kind, type_number=spec["type_number"], layer=int(raw.LayerNumber))
            if not observed or current != observed["properties"]:
                raise CadError("stale_revision", "Объект изменился во время проверки в CAD.")
            guard()
        result = provider.update(kind, port, view, raw, op["params"], bindings)
        if result != ref or reference(raw) != ref or int(raw.DrawingObjectType) != spec["type_number"]:
            raise CadError("native_identity_changed", "Нативная ссылка или тип изменились при правке.",
                           {"before": ref, "after": result})
    return result


def creation_collection(port, view, interface, name, cache):
    """Cache per pinned view and batch only. Add still returns each object's actual native handle."""
    if cache is None:
        return getattr(port.cast(view, interface), name)
    key = interface, name
    if key not in cache:
        cache[key] = getattr(port.cast(view, interface), name)
    return cache[key]


def put_entity(port, view, op, bindings, *, collection_cache=None):
    kind, p = op["op"], op["params"]
    if kind in tool_registry.operations():
        create = tool_registry.operations()[kind][0].create
        if collection_cache is None:
            return create(kind, port, view, p, bindings)
        return create(kind, port, view, p, bindings, collection_cache=collection_cache)
    label = (dimension_label.normalize(p["dimension_label"])
             if kind == "dimension" and "dimension_label" in p else None)
    if kind == "hatch":
        if "boundary_loops" in p:
            return native_hatch.create(port, view, p)
        raise CadError("ui_required", "Постройте штриховку с выбором внешнего контура и островов через интерфейс.")
    code = DIMENSIONS.get(p.get("kind")) if kind == "dimension" else CODE.get(kind)
    if code is None or code == 13:
        raise CadError("ui_required", "Для этой операции требуется штатная команда в интерфейсе.")
    style = named_style(p.get("style", "Основная")) if kind in ("line", "circle", "arc", "spline") else None
    target = None
    if "target" in p:
        # A position arrow can identify any planned closed curve. Only dimensions
        # and centre marks require a circular BaseObject on their native interface.
        allowed = (1, 2, 3, 80) if kind == "position_leader" else (2, 3)
        target = bound_object(port, view, bindings, p["target"], allowed)
    if kind == "center_mark" and target is not None and int(target.DrawingObjectType) != 2:
        raise CadError("invalid_target", "Для обозначения центра требуется окружность.")
    _, interface, collection, concrete = TYPES[code]
    seq = creation_collection(port, view, interface, collection, collection_cache)
    raw = seq.Add(21) if kind == "position_leader" else seq.Add()
    obj = port.cast(raw, concrete)
    drawing = port.cast(raw, "IDrawingObject")
    drawing.DrawingObjectParamType = -7
    if int(drawing.DrawingObjectParamType) != -7:
        raise CadError("coordinate_frame_unavailable", "Не подтверждена запись в системе координат вида.")
    if style is not None:
        obj.Style = style
    if kind in ("line", "arc"):
        obj.X1, obj.Y1 = p["start"]
        obj.X2, obj.Y2 = p["end"]
    if kind == "circle":
        obj.Xc, obj.Yc = p["center"]
        obj.Radius = p["radius"]
    elif kind == "arc":
        obj.X3, obj.Y3 = p["through"]
    elif kind == "spline":
        obj.PointsBuildingType = 2  # interpolation, chord-length parameterization
        obj.Closed = False
        for idx, (x, y) in enumerate(p["points"]):
            if not obj.AddPointByParam(idx, x, y, 0, 0., 0., 0.):
                raise CadError("native_update_failed", "Не удалось добавить точку сплайна.", {"index": idx})
    elif kind == "center_mark" and target is None:
        put_free_center(obj, view, p)
    elif kind == "center_mark":
        obj.BaseObject = target
        obj.X, obj.Y = p["center"]
        obj.SignType = 2 if len(p["axes"]) == 2 else 1
        obj.Angle = 90. if p["axes"] == ["vertical"] else 0.
        # ksSemiAxisTypeEnum: X+, X-, Y+, Y- in the marker's own rotated frame.
        for axis in range(4 if len(p["axes"]) == 2 else 2):
            obj.SetSemiAxisAutoLength(axis, True)
    elif kind == "position_leader":
        branches = port.cast(obj, "IBranchs")
        branches.X0, branches.Y0 = p["shelf"]
        if not branches.AddBranchByPoint(0, *p["tip"]):
            raise CadError("native_update_failed", "Не удалось задать точку указания позиции.")
        obj.ShelfVisible = True
        obj.Positions.Str = p["text"]
    elif kind == "dimension":
        options = port.cast(obj, "IDimensionParams")
        options.InitDefaultValues()
        layout = p.get("dimension_layout")
        if layout:
            write_dimension_layout(options, layout)
        if code == 9:
            write_dimension_heads(options, p)
            if layout:
                obj.Orientation = ORIENTATIONS[p.get("orientation", "aligned")]
            obj.X1, obj.Y1 = p["start"]
            obj.X2, obj.Y2 = p["end"]
            obj.X3, obj.Y3 = p["position"]
            if not layout:
                obj.Orientation = ORIENTATIONS[p.get("orientation", "aligned")]
        else:
            cx, cy = p["center"]
            x, y = p["position"]
            if target is None:
                obj.Xc, obj.Yc = cx, cy
                obj.Radius = p["radius"]
            else:
                obj.BaseObject = target
            if layout:
                put_radial_shelf(obj, options, view, p)
            else:
                obj.Angle = math.degrees(math.atan2(y - cy, x - cx))
                obj.ShelfX, obj.ShelfY = x, y
        text = port.cast(obj, "IDimensionText")
        if label is None:
            text.AutoNominalValue = True
        else:
            dimension_label.write(text, label)
    if not drawing.Update():
        raise CadError("native_update_failed", "КОМПАС не подтвердил создание объекта.")
    if kind == "dimension" and code == 9 and p.get("dimension_layout", {}).get("text_placement") == "manual":
        correct_linear_manual_position(port, drawing, obj, p)
    return reference(drawing)
