"""API7 ksDrRectangle. Keep one editable object with four indexed corners."""

from contextlib import suppress

from .common import CadError
from .geometry import number, point


SDK = "https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/"
HELP = "https://help.ascon.ru/KOMPAS/24/ru-RU/"
PAGES = ["prjamougolqnik.html#rectanguler", "1484_priyemu.html"]
TYPE_NUMBER = 35
CORNER_TYPES = {"plain": 0, "chamfer": 1, "fillet": 2}  # ksCornerTypeEnum
CORNER_FIELDS = {"plain": (), "chamfer": ("l1", "l2"), "fillet": ("radius",)}
LENGTH = {"type": "number", "units": "mm", "exclusiveMinimum": 0}
EXTENT = {"type": "number", "units": "mm", "not": {"const": 0}}
PARAMETERS = {
    "origin": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
               "units": "mm", "description": "Первая вершина, базовая точка IRectangle.X и Y."},
    "width": {**EXTENT, "description": "Ширина со знаком по локальной оси X."},
    "height": {**EXTENT, "description": "Высота со знаком по локальной оси Y."},
    "angle_deg": {"type": "number", "units": "deg", "default": 0,
                  "description": "Угол стороны от оси X выбранной системы координат."},
    "style": {"oneOf": [{"type": "string"}, {"type": "integer", "minimum": 1, "maximum": 2147483647}],
              "default": "Основная", "description": "Имя стандартного стиля линии или номер стиля документа."},
    "corners": {"type": "array", "minItems": 4, "maxItems": 4, "units": "mm",
                "description": "Все четыре угла в порядке индексов API7. По умолчанию без обработки. "
                               "У фаски l1 и l2 задают длины вдоль первого и второго сегмента.",
                "items": {"oneOf": [
                    {"type": "object", "properties": {"kind": {"const": name}, **dict.fromkeys(fields, LENGTH)},
                     "required": ["kind", *fields], "additionalProperties": False}
                    for name, fields in CORNER_FIELDS.items()]}},
}
TOOLS = {
    "rectangle": {
        "type_number": TYPE_NUMBER,
        "title": "Прямоугольник",
        "aliases": ["Прямоугольник по двум вершинам"],
        "parameters": PARAMETERS,
        "partial_edit": True,
        "help_ids": PAGES,
        "sources": [*(HELP + name for name in PAGES), *(SDK + name for name in (
            "irectangle.html", "irectangles_add.html", "irectangle_getcorner.html",
            "irectangle_setcorner.html", "kscornertypeenum.html"))],
        "example": {"id": "frame", "op": "rectangle", "origin": [20, 25], "width": 40,
                    "height": 15, "angle_deg": 30, "style": "Тонкая"},
    },
}


def _style(code):
    from .native_drawing import STYLES

    if type(code) is not int or not 1 <= code <= 2147483647:
        raise CadError("unsupported_style", "Нужен положительный номер стиля линии документа.")
    return STYLES.get(code, code)


def _corners(items, projection, width, height):
    if not isinstance(items, list) or len(items) != 4:
        raise CadError("invalid_rectangle", "Задайте параметры четырёх углов прямоугольника.")
    result = []
    minimum_cuts = []
    for i, row in enumerate(items):
        name = row.get("kind") if isinstance(row, dict) else None
        if (not isinstance(name, str) or name not in CORNER_FIELDS
                or row.keys() != {"kind", *CORNER_FIELDS[name]}):
            raise CadError("invalid_rectangle", "Проверьте тип и параметры угла.", {"index": i})
        sizes = {key: projection.length(row[key], f"corners[{i}].{key}") for key in CORNER_FIELDS[name]}
        if max(sizes.values(), default=0) > max(width, height):
            raise CadError("invalid_rectangle", "Размер обработки превышает длину стороны.", {"index": i})
        minimum_cuts.append(min(sizes.values(), default=0))
        result.append({"kind": name, **sizes})
    # Each corner consumes at least this much of a short side. Reject impossible
    # pairs even in the best ordering, without guessing the SDK's L1 direction.
    a, b, c, d = sorted(minimum_cuts)
    if max(a + d, b + c) > min(width, height):
        raise CadError("invalid_rectangle", "Обработка углов не помещается на коротких сторонах.")
    return result


def normalize(kind, params, projection):
    from .native_drawing import named_style

    if not isinstance(params, dict) or params.keys() - PARAMETERS.keys():
        raise CadError("unknown_parameters", "Проверьте параметры прямоугольника.")
    def extent(key):
        value = number(params.get(key), key)
        return projection.length(abs(value), key) * (-1 if value < 0 else 1)

    style = params.get("style", "Основная")
    values = {"origin": projection.point(params.get("origin"), "origin"),
              "width": extent("width"),
              "height": extent("height"),
              "angle_deg": (number(params.get("angle_deg", 0), "angle_deg") % 360 + projection.rotation_deg) % 360,
              "style": _style(named_style(style) if isinstance(style, str) else style)}
    items = params.get("corners", [{"kind": "plain"} for _ in range(4)])
    values["corners"] = _corners(items, projection, abs(values["width"]), abs(values["height"]))
    return values, dict(values)


def edit_parameters(kind, properties, patch):
    missing = PARAMETERS.keys() - properties.keys()
    if missing:
        raise CadError("scope_unobservable", "Для правки прямоугольника требуется полное чтение его параметров.",
                       {"fields": sorted(missing)})
    return {**{field: properties[field] for field in PARAMETERS}, **patch}


def _read_corner(obj, index):
    from .native_drawing import sdk_flag

    ok, code, l1, l2 = obj.GetCorner(index)
    if not sdk_flag(ok) or type(code) is not int or code not in CORNER_TYPES.values():
        raise ValueError(f"Не подтверждена обработка угла с индексом {index}.")
    if code == CORNER_TYPES["chamfer"]:
        return {"kind": "chamfer", "l1": number(l1, "l1"), "l2": number(l2, "l2")}
    if code == CORNER_TYPES["fillet"]:
        return {"kind": "fillet", "radius": number(l1, "radius")}
    return {"kind": "plain"}


def read(kind, port, raw, view):
    """The inventory caller establishes the matrix and independently marks any gaps."""
    obj = port.cast(raw, "IRectangle")
    result = {}
    for field, read_value in (
        ("origin", lambda: point([obj.X, obj.Y], "origin")),
        ("width", lambda: number(obj.Width, "width")),
        ("height", lambda: number(obj.Height, "height")),
        ("angle_deg", lambda: number(obj.Angle, "angle_deg") % 360),
        ("style", lambda: _style(obj.Style)),
        ("corners", lambda: [_read_corner(obj, i) for i in range(4)]),
    ):
        try:
            result[field] = read_value()
        except Exception as exc:
            result.setdefault("_warnings", {})[field] = str(exc)
    return result


def _write(port, raw, params, *, creating):
    from .native_drawing import named_style, reference, sdk_flag, temporary_view_matrix

    drawing = port.cast(raw, "IDrawingObject")
    if int(drawing.DrawingObjectType) != TYPE_NUMBER:
        raise CadError("invalid_target", "Ожидается прямоугольник КОМПАСа.")
    obj = port.cast(drawing, "IRectangle")
    with temporary_view_matrix(drawing, True):
        if "origin" in params:
            obj.X, obj.Y = params["origin"]
        for field, attr in (("width", "Width"), ("height", "Height"), ("angle_deg", "Angle")):
            if field in params:
                setattr(obj, attr, params[field])
        if "style" in params:
            style = params["style"]
            obj.Style = named_style(style) if isinstance(style, str) else style
        for i, row in enumerate(params.get("corners", ())):
            if creating and row["kind"] == "plain":
                continue
            code = CORNER_TYPES[row["kind"]]
            l1 = row.get("radius", row.get("l1", 0.0))
            if not sdk_flag(obj.SetCorner(i, code, l1, row.get("l2", 0.0))):
                raise CadError("native_update_failed", "КОМПАС отклонил обработку угла.", {"index": i})
        if not sdk_flag(drawing.Update()):
            raise CadError("native_update_failed", "КОМПАС не подтвердил изменение прямоугольника.")
        return reference(drawing)


def create(kind, port, view, params, bindings, *, collection_cache=None):
    from .native_drawing import creation_collection

    collection = creation_collection(port, view, "IDrawingContainer", "Rectangles", collection_cache)
    raw = collection.Add()
    try:
        return _write(port, raw, params, creating=True)
    except Exception:
        with suppress(Exception):
            port.cast(raw, "IDrawingObject").Delete()
        raise


def update(kind, port, view, raw, params, bindings):
    from .native_drawing import reference

    ref = reference(raw)
    if _write(port, raw, params, creating=False) != ref:
        raise CadError("native_identity_changed", "При правке изменилась ссылка на прямоугольник.")
    return ref
