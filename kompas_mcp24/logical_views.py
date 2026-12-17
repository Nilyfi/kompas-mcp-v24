"""Resolve named drawing regions and convert geometry into a physical view.

Each frame maps a local point to sheet millimetres by translation, positive
uniform scale and counterclockwise rotation. Logical regions describe planned
coordinates only. They do not assign existing physical objects to a region.
"""

import math

from .common import CadError
from .geometry import is_number, number, point


SHEET = {"origin": [0, 0], "scale": 1, "angle_deg": 0}


def _positive(value, field):
    value = number(value, field)
    if value <= 0:
        raise CadError("invalid_number", "Масштаб и длина должны быть положительными.", {"field": field})
    return value


def _rotation(degrees):
    angle = degrees % 360
    if angle % 90 == 0:
        return ((1, 0), (0, 1), (-1, 0), (0, -1))[int(angle / 90)]
    theta = math.radians(angle)
    return math.cos(theta), math.sin(theta)


def _rotate(vector, rotation):
    x, y = vector
    cosine, sine = rotation
    return [cosine * x - sine * y, sine * x + cosine * y]


def _native_name(selector, native_views, logical_name):
    if type(selector) not in (str, int):
        raise CadError("invalid_native_view", "Укажите имя или целый номер физического вида.",
                       {"logical_view": logical_name})
    matches = []
    for name, description in native_views.items():
        number_id = description.get("native_view")
        native_names = (name, description.get("native_name"))
        if (isinstance(selector, str) and selector in native_names
                or type(number_id) is int and selector in (number_id, str(number_id))):
            matches.append(name)
    if len(matches) != 1:
        raise CadError("ambiguous_native_view" if matches else "unknown_native_view",
                       "Привязка должна указывать ровно один фактический вид.",
                       {"logical_view": logical_name, "selector": selector, "matches": matches})
    return matches[0]


def resolve_logical_views(native_views, *declarations):
    """Resolve names/numbers up front and reject conflicting or shadowed bindings."""
    aliases = {}
    fields = {"native_view", "origin", "scale", "angle_deg"}
    for declared in declarations:
        if not isinstance(declared, dict):
            raise CadError("invalid_logical_views", "Логические виды задаются именованным словарём.")
        for name, description in declared.items():
            if not isinstance(name, str) or not name or name.strip() != name or not name.isprintable():
                raise CadError("invalid_logical_view", "Требуется однозначное имя логического вида.")
            if name in native_views:
                raise CadError("ambiguous_view", "Имя логической области совпадает с именем физического вида.",
                               {"view": name})
            if not isinstance(description, dict) or set(description) != fields:
                raise CadError("invalid_logical_view", "Нужны native_view, origin, scale и angle_deg.",
                               {"logical_view": name})
            resolved = {
                "native_view": _native_name(description["native_view"], native_views, name),
                "origin": point(description["origin"], "logical_view.origin"),
                "scale": _positive(description["scale"], "logical_view.scale"),
                "angle_deg": number(description["angle_deg"], "logical_view.angle_deg") % 360,
            }
            if name in aliases and aliases[name] != resolved:
                raise CadError("logical_view_conflict", "Описание логической области расходится с метаданными.",
                               {"logical_view": name})
            aliases[name] = resolved
    return aliases


class Projection:
    """Similarity transformation from the input frame into the real view."""

    def __init__(self, source, target):
        self.source = source
        self.target = target
        self.factor = _positive(source["scale"] / target["scale"], "view.length_factor")
        self.rotation_deg = (source["angle_deg"] % 360 - target["angle_deg"] % 360) % 360
        self.rotation = _rotation(self.rotation_deg)
        self.inverse_target = _rotation(-target["angle_deg"])
        delta = [(a - b) / target["scale"] for a, b in zip(source["origin"], target["origin"])]
        self.offset = point(_rotate(delta, self.inverse_target), "view.origin")

    def point(self, value, field):
        p = point(value, field)
        if self.source is SHEET:
            # Subtract before scaling to retain small offsets from a large sheet origin.
            delta = [(a - b) / self.target["scale"] for a, b in zip(p, self.target["origin"])]
            return point(_rotate(delta, self.inverse_target), field)
        rotated = _rotate(p, self.rotation)
        return point([o + self.factor * v for o, v in zip(self.offset, rotated)], field)

    def direction(self, value):
        return point(_rotate(value, self.rotation), "direction")

    def length(self, value, field):
        return _positive(_positive(value, field) * self.factor, field)

    def hatch_angle(self, value):
        return (number(value, "angle_deg") % 180 + self.rotation_deg % 180) % 180

    def orientation(self, value):
        if value == "aligned":
            return value
        if value not in ("horizontal", "vertical"):
            raise CadError("invalid_orientation", "Неизвестное направление размера или оси.",
                           {"orientation": value})
        if self.rotation_deg % 90 != 0:
            raise CadError("unsupported_orientation", "После поворота направление не параллельно осям физического вида.",
                           {"orientation": value, "rotation_deg": self.rotation_deg})
        if int(self.rotation_deg / 90) % 2:
            return "vertical" if value == "horizontal" else "horizontal"
        return value


def projection_for(name, frame, native_views, aliases):
    if name in aliases:
        source = aliases[name]
        native_name = source["native_view"]
    elif name in native_views:
        source = native_views[name]
        native_name = name
    else:
        raise CadError("unknown_view", "Вид отсутствует в метаданных.", {"view": name})
    if frame not in ("view_mm", "sheet_mm"):
        raise CadError("unknown_frame", "Укажите view_mm или sheet_mm.", {"frame": frame})
    return Projection(SHEET if frame == "sheet_mm" else source, native_views[native_name])


def project_region(region, native_views, aliases):
    """Provide an inspectable AABB and retain actual corners on oblique rotations."""
    if not isinstance(region, dict) or set(region) - {"view", "frame", "bounds"}:
        raise CadError("invalid_region", "Участок задаётся именем вида и четырьмя границами.")
    view = region.get("view")
    bounds = region.get("bounds")
    if (not isinstance(view, str) or not isinstance(bounds, list) or len(bounds) != 4
            or not all(map(is_number, bounds)) or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]):
        raise CadError("invalid_region", "Укажите непустой прямоугольник в координатах вида.")
    transform = projection_for(view, region.get("frame", "view_mm"), native_views, aliases)
    x0, y0, x1, y1 = bounds
    corners = [transform.point(p, "region") for p in ([x0, y0], [x1, y0], [x1, y1], [x0, y1])]
    xs, ys = zip(*corners)
    native_bounds = [min(xs), min(ys), max(xs), max(ys)]
    if native_bounds[0] >= native_bounds[2] or native_bounds[1] >= native_bounds[3]:
        raise CadError("invalid_region", "Преобразованные границы участка неразличимы.")
    return {"view": aliases.get(view, {}).get("native_view", view), "bounds": native_bounds,
            "corners": corners, "exact": transform.rotation_deg % 90 == 0}
