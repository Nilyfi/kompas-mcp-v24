"""Numeric definitions for three native v24 drawing objects and a free centre marker."""

import math
from contextlib import suppress

from . import dimension_label
from .common import CadError
from .designations import ARROW
from .geometry import arc_geometry, number


SDK = "https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/"
HELP = "https://help.ascon.ru/KOMPAS/24/ru-RU/"
INTERFACES = {
    "contour": ("IDrawingContainer", "DrawingContours", "IDrawingContour"),
    "angular_dimension": ("ISymbols2DContainer", "AngleDimensions", "IAngleDimension"),
    "break_line_dimension": ("ISymbols2DContainer", "BreakLineDimensions", "IBreakLineDimension"),
}
SEGMENTS = {"line": (1, "IContourLineSegment"), "arc": (3, "IContourArc")}
SEGMENT_KINDS = {code: kind for kind, (code, _) in SEGMENTS.items()}
PLACEMENTS = {"automatic": 0, "manual": 1, "shelf": 2}
SHELF_DIRECTIONS = {"none": 0, "left": -1, "right": 1, "up": 2, "down": 3}
ANGLE_TYPES = {"minimum": 0}
ARROW_POSITIONS = {"inside": 0, "outside": 1, "automatic": 2}
# ksArrowEnum values 12 and 13 are available for leaders only.
DIMENSION_HEADS = {name: code for name, code in ARROW.items() if code <= 11}
HEAD_FIELDS = {"arrow_type1": "ArrowType1", "arrow_type2": "ArrowType2"}
HEAD_PARAMETERS = {
    key: {"type": "string", "enum": list(DIMENSION_HEADS),
          "description": f"Наконечник у {ordinal} выносной линии. Без поля действует оформление документа."}
    for key, ordinal in (("arrow_type1", "первой"), ("arrow_type2", "второй"))
}


def _point_field(description):
    return {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
            "units": "mm", "description": description}


_DIM_PARAMETERS = {
    "start": _point_field("Обязательная первая точка привязки размера."),
    "end": _point_field("Обязательная вторая точка привязки размера."),
    "position": _point_field("Обязательная точка размещения размерной линии; для полки задаёт начало ножки."),
    "dimension_label": {"type": "object",
                        "description": "Надпись IDimensionText, включая код знака 1 для Ø."},
    "text_placement": {"type": "string", "enum": list(PLACEMENTS), "default": "automatic",
                       "description": "Режим размещения надписи."},
    "shelf": {**_point_field("Начало выносной полки."), "condition": "text_placement=shelf"},
    "shelf_direction": {"type": "string", "enum": ["left", "right", "up", "down"],
                        "condition": "text_placement=shelf",
                        "description": "Направление полки по осям листа. В режиме с полкой обязательно."},
    "arrow_position": {"type": "string", "enum": list(ARROW_POSITIONS),
                       "description": "Штатное размещение стрелок IDimensionParams.ArrowPos."},
}

TOOLS = {
    "contour": {
        "type_number": 26,
        "title": "Контур",
        "parameters": {
            "style": {"type": "string", "default": "Основная",
                      "description": "Имя стандартного стиля линии КОМПАС."},
            "closed": {"type": "boolean", "default": False,
                       "description": "У замкнутого контура конец последнего сегмента совпадает с началом первого."},
            "segments": {"type": "array", "minItems": 1,
                         "description": "Последовательность стыкующихся отрезков и дуг.",
                         "items": {"type": "object", "properties": {
                             "kind": {"type": "string", "enum": list(SEGMENTS)},
                             "start": _point_field("Начало сегмента."),
                             "end": _point_field("Конец сегмента."),
                             "through": {**_point_field("Промежуточная точка дуги."), "condition": "kind=arc"}},
                             "required": ["kind", "start", "end"], "additionalProperties": False}},
        },
        "sources": [HELP + "cm_assemblycontour.html", *(SDK + name for name in
                    ("idrawingcontours_add.html", "idrawingcontour.html", "icontour.html",
                     "icontour_addsegment.html", "icontoursegment.html", "icontourarc.html"))],
        "help_ids": ["cm_assemblycontour.html"],
        "aliases": ["Контур", "Собрать контур"],
        "evidence_fields": ["segment_count"],
        "example": {"id": "profile", "op": "contour", "style": "Основная", "closed": True, "segments": [
            {"kind": "line", "start": [15, 20], "end": [25, 20]},
            {"kind": "arc", "start": [25, 20], "through": [20, 25], "end": [15, 20]}]},
    },
    "angular_dimension": {
        "type_number": 10,
        "title": "Угловой размер",
        "parameters": {
            **_DIM_PARAMETERS,
            **HEAD_PARAMETERS,
            "center": _point_field("Обязательная вершина пересечения направлений."),
            "angle_type": {"type": "string", "enum": list(ANGLE_TYPES), "default": "minimum",
                           "description": "Поддерживается минимальный угол между прямыми."},
            "clockwise": {"type": "boolean",
                          "description": "Требуемое направление размерной дуги SDK, если задано. Зависит от сектора X3/Y3."},
        },
        "sources": [HELP + "cm_dima.html", *(SDK + p for p in ("iangledimensions_add.html", "iangledimension.html",
                    "iangledimension_direction.html", "idimensionparams_props.html"))],
        "help_ids": ["cm_dima.html"],
        "aliases": ["Простой угловой размер"],
        "evidence_fields": ["radius", "angle1_deg", "angle2_deg", "nominal_value", "text_position",
                            "has_base_object"],
        "example": {"id": "angle", "op": "angular_dimension", "center": [30, 40], "start": [29, 40],
                    "end": [32, 38], "position": [27, 41.5], "clockwise": True},
    },
    "break_line_dimension": {
        "type_number": 38,
        "title": "Линейный размер с обрывом",
        "parameters": {
            **_DIM_PARAMETERS,
            "dimension_label": {"type": "object", "required": True,
                                "description": "Без оси укажите auto_nominal=false, строку nominal_text и знак, "
                                               "например sign=1 для Ø. Ассоциативный вариант с осью не записывается."},
        },
        "sources": [HELP + "cm_cut_diml.html", *(SDK + p for p in ("ibreaklinedimension.html",
                    "ibreaklinedimension_props.html", "ibreaklinedimension_x3.html",
                    "ibreaklinedimension_shelfx.html", "idimensionparams_props.html"))],
        "help_ids": ["cm_cut_diml.html"],
        "aliases": ["Линейный с обрывом"],
        "evidence_fields": ["direction", "line_position", "nominal_value", "text_position", "has_base_object"],
        "example": {"id": "diameter_example", "op": "break_line_dimension", "start": [9, 12], "end": [3, 12],
                    "position": [3, 5], "dimension_label": {"sign": 1, "auto_nominal": False, "nominal_text": "18"}},
    },
}


def _require(condition, message, **details):
    if not condition:
        raise CadError("invalid_detail_geometry", message, details)


def _enum(params, field, choices, default):
    value = params.get(field, default)
    _require(isinstance(value, str) and value in choices, "Недопустимый вариант параметра.", field=field)
    return value


def dimension_heads(params):
    return {field: _enum(params, field, DIMENSION_HEADS, None) for field in HEAD_FIELDS if field in params}


def read_dimension_heads(get_options, record):
    for field, attr in HEAD_FIELDS.items():
        record(field, lambda attr=attr: _name(DIMENSION_HEADS, getattr(get_options(), attr)))


def write_dimension_heads(options, params):
    for field, attr in HEAD_FIELDS.items():
        if field in params:
            setattr(options, attr, DIMENSION_HEADS[params[field]])


def _angle(center, p):
    return math.degrees(math.atan2(p[1] - center[1], p[0] - center[0])) % 360


def _minor_angle(angle1, angle2):
    delta = (angle2 - angle1) % 180
    return min(delta, 180 - delta)


def _break_direction(start, end, position):
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy)
    _require(length > 1e-9 and math.isfinite(length), "Точки привязки размера должны различаться.")
    normal = [-dy / length, dx / length]
    side = sum((p - e) * n for p, e, n in zip(position, end, normal))
    _require(math.isfinite(side) and abs(side) > 1e-9, "Положение размера должно быть вне линии привязки.")
    return normal if side > 0 else [-x for x in normal]


def _contour_params(params, projection):
    from .native_drawing import STYLES, named_style

    style = STYLES[named_style(params.get("style", "Основная"))]
    closed = params.get("closed", False)
    _require(type(closed) is bool, "Для closed требуется логическое значение.")
    segments = params.get("segments")
    _require(isinstance(segments, list) and segments, "Задайте хотя бы один сегмент контура.")
    normalized, observed = [], []
    for index, s in enumerate(segments):
        _require(isinstance(s, dict), "Сегмент должен быть объектом.", index=index)
        kind = s.get("kind")
        _require(isinstance(kind, str) and kind in SEGMENTS, "Поддерживаются отрезки и дуги.", index=index)
        required = {"kind", "start", "end"} | ({"through"} if kind == "arc" else set())
        _require(s.keys() == required, "Проверьте поля сегмента.", index=index)
        row = {"kind": kind, **{p: projection.point(s[p], f"segments[{index}].{p}") for p in ("start", "end")}}
        length = math.dist(row["start"], row["end"])
        _require(math.isfinite(length) and length > 1e-9, "У сегмента должна быть конечная положительная длина.", index=index)
        if normalized:
            _require(math.dist(normalized[-1]["end"], row["start"]) <= 1e-7,
                     "Соседние сегменты должны стыковаться в указанном порядке.", index=index)
        geometry = dict(row)
        if kind == "arc":
            row["through"] = projection.point(s["through"], f"segments[{index}].through")
            geometry.update(arc_geometry(row["start"], row["through"], row["end"]))
        normalized.append(row)
        observed.append(geometry)
    if closed:
        _require(math.dist(normalized[-1]["end"], normalized[0]["start"]) <= 1e-7,
                 "Концы замкнутого контура должны совпадать.")
        _require(len(normalized) != 2 or any(s["kind"] == "arc" for s in normalized),
                 "Два отрезка не могут образовать замкнутый контур.")
    return ({"segments": normalized, "closed": closed, "style": style},
            {"segments": observed, "closed": closed, "style": style, "segment_count": len(observed)})


def _dimension_params(kind, params, projection):
    q = {name: projection.point(params.get(name), name) for name in ("start", "end", "position")}
    q["text_placement"] = _enum(params, "text_placement", PLACEMENTS, "automatic")
    if q["text_placement"] == "shelf":
        q["shelf"] = projection.point(params.get("shelf"), "shelf")
        q["shelf_direction"] = _enum(params, "shelf_direction", _DIM_PARAMETERS["shelf_direction"]["enum"], None)
    else:
        _require(not {"shelf", "shelf_direction"} & params.keys(), "Параметры полки требуют text_placement=shelf.")
    if "arrow_position" in params:
        q["arrow_position"] = _enum(params, "arrow_position", ARROW_POSITIONS, None)
    q["dimension_label"] = dimension_label.normalize(params.get("dimension_label", {}))
    expected = {"has_base_object": False}
    if kind == "angular_dimension":
        q.update(dimension_heads(params))
        center = q["center"] = projection.point(params.get("center"), "center")
        q["angle_type"] = _enum(params, "angle_type", ANGLE_TYPES, "minimum")
        for field in ("start", "end", "position"):
            _require(math.dist(center, q[field]) > 1e-9, "Точка совпадает с вершиной угла.", field=field)
        q["angle1_deg"], q["angle2_deg"] = (_angle(center, q[field]) for field in ("start", "end"))
        q["radius"] = math.dist(center, q["position"])
        angle = _minor_angle(q["angle1_deg"], q["angle2_deg"])
        _require(angle > 1e-8 and math.isfinite(q["radius"]), "Точки не задают ненулевой угол конечного радиуса.")
        expected["nominal_value"] = angle
        if "clockwise" in params:
            _require(type(params["clockwise"]) is bool, "Для clockwise требуется логическое значение.")
            q["clockwise"] = params["clockwise"]
    else:
        label = q["dimension_label"]
        _require(not label["auto_nominal"] and label["nominal_text"].strip(),
                 "Для размера с обрывом без оси задайте непустую ручную надпись.")
        expected.update(direction=_break_direction(q["start"], q["end"], q["position"]), nominal_value=0.0)
    return q, {**q, **expected}


def normalize(kind, params, projection):
    _require(isinstance(params, dict) and not (params.keys() - TOOLS[kind]["parameters"].keys()),
             "Проверьте поля операции.", operation=kind)
    if kind == "contour":
        return _contour_params(params, projection)
    return _dimension_params(kind, params, projection)


class _Observations(dict):
    def record(self, key, reader):
        try:
            self[key] = reader()
        except Exception as exc:
            self.setdefault("_warnings", {})[key] = str(exc)

    def unavailable(self, keys, reason):
        self.setdefault("_warnings", {}).update(dict.fromkeys(keys, reason))


def _name(choices, code):
    return next(name for name, value in choices.items() if value == int(code))


def _xy(o, x, y):
    from .native_drawing import point
    return point(o, x, y)


def _put_xy(o, x, y, value):
    setattr(o, x, value[0])
    setattr(o, y, value[1])


def _read_segments(c, port, count):
    from .native_drawing import number as sdk_number, sdk_flag

    if not count:
        raise ValueError("КОМПАС не вернул сегменты контура.")
    segments = []
    for index in range(count):
        raw = port.cast(c.Segment(index), "IContourSegment")
        code = int(raw.SegmentType)
        if code not in SEGMENT_KINDS:
            raise ValueError(f"Сегмент {index}: тип SDK {code} пока не поддерживается.")
        kind = SEGMENT_KINDS[code]
        obj = port.cast(raw, SEGMENTS[kind][1])
        row = {"kind": kind, "start": _xy(obj, "X1", "Y1"), "end": _xy(obj, "X2", "Y2")}
        if kind == "arc":
            row.update(center=_xy(obj, "Xc", "Yc"), radius=sdk_number(obj.Radius),
                       ccw=not sdk_flag(obj.Direction))
        segments.append(row)
    return segments


def _read_contour(port, raw, obj, in_view):
    from .native_drawing import STYLES, sdk_flag

    c = port.cast(raw, "IContour")
    result = _Observations()
    def curve_style():
        value = int(obj.Style)
        return STYLES.get(value, value)

    result.record("style", curve_style)
    result.record("closed", lambda: sdk_flag(c.Closed))
    result.record("segment_count", lambda: int(c.Count))
    if in_view:
        result.record("segments", lambda: _read_segments(c, port, result["segment_count"]))
    else:
        result.unavailable(("segments",), "SDK не подтвердил координаты вида (-7).")
    return dict(result)


def text_position(port, raw):
    from .native_drawing import number as sdk_number, sdk_flag

    valid, x, y = port.cast(raw, "IDimension2D").GetTextPosition()
    if not sdk_flag(valid):
        raise ValueError("КОМПАС не вернул точку размерной надписи.")
    return [sdk_number(x), sdk_number(y)]


def _read_dim(kind, port, raw, obj, view, in_view):
    from .native_drawing import number as sdk_number, sdk_flag

    result = _Observations()
    interfaces = {}

    def get(interface):
        if interface not in interfaces:
            interfaces[interface] = port.cast(raw, interface)
        return interfaces[interface]

    angular = kind == "angular_dimension"
    bases = ("BaseObject1", "BaseObject2") if angular else ("BaseObject",)
    result.record("has_base_object", lambda: any(getattr(obj, name) is not None for name in bases))
    result.record("nominal_value", lambda: sdk_number(get("IDimensionText").NominalValue))
    result.record("dimension_label", lambda: dimension_label.read(get("IDimensionText")))
    if "dimension_label" in result and hasattr(get("IDimensionText"), "ToleranceOn"):
        result.record("dimension_format", lambda: dimension_label.read_format(get("IDimensionText")))
    result.record("text_placement", lambda: _name(PLACEMENTS, get("IDimensionParams").TextType))
    result.record("arrow_position", lambda: _name(ARROW_POSITIONS, get("IDimensionParams").ArrowPos))
    result.record("shelf_direction", lambda: _name(SHELF_DIRECTIONS, get("IDimensionParams").ShelfDirection))
    if angular:
        read_dimension_heads(lambda: get("IDimensionParams"), result.record)
        result.record("angle_type", lambda: _name(ANGLE_TYPES, obj.DimensionType))
        result.record("clockwise", lambda: sdk_flag(obj.Direction))
    on_shelf = result.get("text_placement") == "shelf"
    fields = {"start": ("X1", "Y1"), "end": ("X2", "Y2"), "position": ("X3", "Y3")}
    if on_shelf and angular:
        fields["shelf"] = ("ShelfX", "ShelfY")
    elif on_shelf:
        # When a break dimension is on a shelf, API7 retains the placement
        # input in ShelfX/Y and extends X3/Y3 along the dimension line.
        fields["position"] = ("ShelfX", "ShelfY")
        fields["line_position"] = ("X3", "Y3")
    if angular:
        fields["center"] = ("Xc", "Yc")
    if not in_view:
        if on_shelf and not angular:
            fields["shelf"] = ("ShelfX", "ShelfY")
        result.unavailable((*fields, "text_position", *(("radius", "angle1_deg", "angle2_deg")
                                                       if angular else ("direction",))),
                           "SDK не подтвердил координаты вида (-7).")
        return dict(result)
    for name, (x, y) in fields.items():
        result.record(name, lambda: _xy(obj, x, y))
    if on_shelf and not angular:
        result.record("shelf", lambda: _break_shelf(result["position"], get("IDimensionParams"), view))
    result.record("text_position", lambda: text_position(port, raw))
    if angular:
        # The SDK stores this particular radius in annotation millimetres, even in -7.
        result.record("radius", lambda: sdk_number(obj.Radius) / sdk_number(view.Scale))
        result.record("angle1_deg", lambda: sdk_number(obj.Angle1) % 360)
        result.record("angle2_deg", lambda: sdk_number(obj.Angle2) % 360)
    elif all(name in result for name in ("start", "end", "position")):
        result.record("direction", lambda: _break_direction(result["start"], result["end"], result["position"]))
    return dict(result)


def _break_shelf(position, options, view):
    from .native_drawing import number as sdk_number

    length = sdk_number(options.ShelfLength) / sdk_number(view.Scale)
    angle = math.radians(sdk_number(options.ShelfAngle))
    return [position[0] + length * math.cos(angle), position[1] + length * math.sin(angle)]


def read(kind, port, raw, view):
    """Read independent properties in the caller's verified API7 matrix."""
    drawing = port.cast(raw, "IDrawingObject")
    obj = port.cast(drawing, INTERFACES[kind][2])
    in_view = int(drawing.DrawingObjectParamType) == -7
    if kind == "contour":
        return _read_contour(port, drawing, obj, in_view)
    return _read_dim(kind, port, drawing, obj, view, in_view)


def _write_contour(port, raw, obj, params):
    from .native_drawing import named_style, sdk_flag

    contour = port.cast(raw, "IContour")
    if int(contour.Count) and not sdk_flag(contour.Clear()):
        raise CadError("native_update_failed", "КОМПАС не очистил сегменты контура.")
    obj.Style = named_style(params["style"])
    for segment in params["segments"]:
        code, interface = SEGMENTS[segment["kind"]]
        part = port.cast(contour.AddSegment(code), interface)
        _put_xy(part, "X1", "Y1", segment["start"])
        _put_xy(part, "X2", "Y2", segment["end"])
        if code == 3:
            _put_xy(part, "X3", "Y3", segment["through"])
    contour.Closed = params["closed"]


def _write_dim(kind, port, drawing, obj, view, params, *, creating):
    angular = kind == "angular_dimension"
    bases = ("BaseObject1", "BaseObject2") if angular else ("BaseObject",)
    if not creating and any(getattr(obj, name) is not None for name in bases):
        raise CadError("unsupported_association", "Числовое редактирование ассоциативного размера недоступно.")
    options = port.cast(drawing, "IDimensionParams")
    if creating:
        options.InitDefaultValues()
    options.TextType = PLACEMENTS[params["text_placement"]]
    options.ShelfDirection = SHELF_DIRECTIONS[params.get("shelf_direction", "none")]
    if "arrow_position" in params:
        options.ArrowPos = ARROW_POSITIONS[params["arrow_position"]]
    if angular:
        write_dimension_heads(options, params)
        obj.DimensionType = ANGLE_TYPES[params["angle_type"]]
        _put_xy(obj, "Xc", "Yc", params["center"])
        obj.Radius = params["radius"] * float(view.Scale)
        obj.Angle1, obj.Angle2 = params["angle1_deg"], params["angle2_deg"]
    _put_xy(obj, "X1", "Y1", params["start"])
    _put_xy(obj, "X2", "Y2", params["end"])
    _put_xy(obj, "X3", "Y3", params["position"])
    if "shelf" in params:
        _put_xy(obj, "ShelfX", "ShelfY", params["shelf"])
    if angular and "clockwise" in params:
        obj.Direction = params["clockwise"]
    dimension_label.write(port.cast(drawing, "IDimensionText"), params["dimension_label"])


def _write(kind, port, view, raw, params, *, creating):
    from .native_drawing import reference, sdk_flag, temporary_view_matrix

    drawing = port.cast(raw, "IDrawingObject")
    if int(drawing.DrawingObjectType) != TOOLS[kind]["type_number"]:
        raise CadError("invalid_target", "Интерфейс КОМПАС вернул объект другого типа.")
    obj = port.cast(drawing, INTERFACES[kind][2])
    with temporary_view_matrix(drawing, True):
        if kind == "contour":
            _write_contour(port, drawing, obj, params)
        else:
            _write_dim(kind, port, drawing, obj, view, params, creating=creating)
        if not sdk_flag(drawing.Update()):
            raise CadError("native_update_failed", "КОМПАС не подтвердил изменение объекта.", {"op": kind})
        return reference(drawing)


def create(kind, port, view, params, bindings, *, collection_cache=None):
    from .native_drawing import creation_collection

    container, collection, _ = INTERFACES[kind]
    sequence = creation_collection(port, view, container, collection, collection_cache)
    raw = sequence.Add(10) if kind == "angular_dimension" else sequence.Add()
    try:
        return _write(kind, port, view, raw, params, creating=True)
    except Exception:
        with suppress(Exception):
            port.cast(raw, "IDrawingObject").Delete()
        raise


def update(kind, port, view, raw, params, bindings):
    from .native_drawing import reference

    original = reference(port.cast(raw, "IDrawingObject"))
    current = _write(kind, port, view, raw, params, creating=False)
    if current != original:
        raise CadError("native_identity_changed", "КОМПАС изменил ссылку при редактировании объекта.",
                       {"before": original, "after": current})
    return current


def _contour_edit_input(row):
    item = {key: row[key] for key in ("kind", "start", "end")}
    if item["kind"] == "arc":
        center, radius = row["center"], row["radius"]
        a, b = (_angle(center, row[key]) for key in ("start", "end"))
        travel = (b - a) % 360 if row["ccw"] else -((a - b) % 360)
        midpoint = math.radians(a + travel / 2)
        item["through"] = [center[0] + radius * math.cos(midpoint),
                           center[1] + radius * math.sin(midpoint)]
    return item


def edit_parameters(kind, properties, patch):
    """Rebuild the numeric input from separately observed properties."""
    allowed = TOOLS[kind]["parameters"].keys()
    _require(isinstance(patch, dict) and patch and patch.keys() <= allowed,
             "Укажите редактируемые поля из карточки команды.", operation=kind)
    if kind == "contour":
        required = {"style", "closed", "segments"}
    else:
        if properties.get("has_base_object") is True:
            raise CadError("unsupported_association", "Числовое редактирование ассоциативного размера недоступно.")
        _require(properties.get("has_base_object") is False,
                 "SDK не подтвердил отсутствие ассоциативной опоры.", operation=kind)
        required = {"start", "end", "position", "text_placement", "arrow_position", "dimension_label"}
        if kind == "angular_dimension":
            required.update(("center", "clockwise", "angle_type"))
        if patch.get("text_placement", properties.get("text_placement")) == "shelf":
            required.update(("shelf", "shelf_direction"))
    missing = required - patch.keys() - properties.keys()
    _require(not missing, "SDK не вернул свойства, необходимые для редактирования.", fields=sorted(missing))
    p = {key: properties[key] for key in required - patch.keys()}
    if kind == "contour" and "segments" in p:
        p["segments"] = [_contour_edit_input(item) for item in p["segments"]]
    return {**p, **patch}


FREE_CENTER_FIELDS = frozenset({"center", "semi_axis_lengths"})


def normalize_free_center(params, projection):
    _require(not params.keys() - {"center", "axes", "semi_axis_lengths"}, "Проверьте поля свободного центра.")
    axes = params.get("axes")
    _require(axes in (["horizontal"], ["vertical"], ["horizontal", "vertical"]),
             "Укажите одну ось или горизонтальную и вертикальную оси в этом порядке.")
    lengths = params.get("semi_axis_lengths")
    _require(isinstance(lengths, list) and len(lengths) == 2 * len(axes),
             "Укажите длины положительной и отрицательной полуосей для каждой оси.")
    center = projection.point(params.get("center"), "center")
    angle = ((90 if axes == ["vertical"] else 0) + projection.rotation_deg) % 360
    _require(angle % 90 == 0, "Поддерживаются оси вдоль осей физического вида.")
    p = {"center": center, "angle_deg": angle,
         "axes": [projection.orientation(axes[0])] if len(axes) == 1 else list(axes),
         "semi_axis_lengths": [projection.length(v, "semi_axis_lengths") for v in lengths]}
    return p, {**p, "has_base_object": False, "native_center_mark_or_circle_axes": True}


def put_free_center(obj, view, params):
    scale = float(view.Scale)
    _put_xy(obj, "X", "Y", params["center"])
    obj.Angle = params["angle_deg"]
    obj.SignType = len(params["axes"])
    for axis, length in enumerate(params["semi_axis_lengths"]):
        obj.SetSemiAxisAutoLength(axis, False)
        obj.SetSemiAxisLength(axis, length * scale)
        obj.SetSemiAxisAutoLength(axis, True)


def free_center_lengths(obj, view):
    from .native_drawing import number as sdk_number

    sign = int(obj.SignType)
    if sign not in (1, 2):
        raise ValueError("У обозначения нет одной или двух осей.")
    return [sdk_number(obj.SemiAxisLength(axis)) / sdk_number(view.Scale) for axis in range(2 * sign)]


DIMENSION_LAYOUT_FIELDS = frozenset({"dimension_layout", "angle_deg"})


def normalize_dimension_layout(p, projection, kind):
    layout = p.get("dimension_layout")
    if "dimension_layout" not in p:
        _require("angle_deg" not in p, "Угол стрелки применим к радиальному размеру с полкой.")
        return {}
    _require(isinstance(layout, dict) and layout.keys() <= {"text_placement", "shelf_direction", "arrow_position"},
             "Проверьте поля dimension_layout.")
    _require(kind in ("linear", "radial"), "Размещение задаётся для линейного или радиального размера.")
    mode = _enum(layout, "text_placement", PLACEMENTS, None)
    direction = _enum(layout, "shelf_direction", SHELF_DIRECTIONS, "none")
    _require((mode == "shelf") == (direction != "none"),
             "Для размещения на полке требуется направление полки.")
    arrow = _enum(layout, "arrow_position", ARROW_POSITIONS, "automatic")
    result = {"dimension_layout": {"text_placement": mode, "shelf_direction": direction, "arrow_position": arrow}}
    if kind == "radial":
        _require(mode == "shelf", "Для радиального размера поддерживается точное размещение на полке.")
        result["angle_deg"] = (number(p.get("angle_deg"), "angle_deg") % 360 + projection.rotation_deg) % 360
    else:
        _require("angle_deg" not in p, "Угол стрелки применим только к радиальному размеру с полкой.")
    return result


def read_dimension_layout(options):
    return {"text_placement": _name(PLACEMENTS, options.TextType),
            "shelf_direction": _name(SHELF_DIRECTIONS, options.ShelfDirection),
            "arrow_position": _name(ARROW_POSITIONS, options.ArrowPos)}


def write_dimension_layout(options, layout):
    mode = PLACEMENTS[layout["text_placement"]]
    options.TextType = mode
    options.ShelfDirection = SHELF_DIRECTIONS[layout["shelf_direction"]]
    options.ArrowPos = ARROW_POSITIONS[layout["arrow_position"]]
    if mode == PLACEMENTS["manual"]:
        options.TextPos = 1  # Nonzero enables explicit text placement in v24.


def put_radial_shelf(obj, options, view, params):
    angle = params["angle_deg"]
    obj.Angle = angle
    dx, dy = (s - c for s, c in zip(params["position"], params["center"]))
    azimuth = math.radians(angle)
    if dx * math.cos(azimuth) + dy * math.sin(azimuth) < 0:
        # A negative, sufficiently long initial leg selects the far side of the
        # circle. Shelf coordinates then recompute the exact length and angle.
        length = (math.hypot(dx, dy) + params["radius"]) * float(view.Scale)
        _require(math.isfinite(length) and length <= 2147483647, "Длина ножки радиального размера выходит за пределы SDK.")
        options.TextPos = -max(2, math.ceil(length))
    _put_xy(obj, "ShelfX", "ShelfY", params["position"])


def correct_linear_manual_position(port, drawing, obj, params):
    from .native_drawing import sdk_flag

    desired = params["position"]
    observed = text_position(port, drawing)
    if math.dist(desired, observed) <= 1e-7:
        return
    # COM applies the measured text-anchor offset during Update. One correction
    # compensates it while preserving the perpendicular dimension-line location.
    _put_xy(obj, "X3", "Y3", [want + (want - got) for want, got in zip(desired, observed)])
    if not sdk_flag(drawing.Update()):
        raise CadError("native_update_failed", "КОМПАС не подтвердил положение размерной надписи.")
