"""Two-dimensional measurements in view millimetres. No CAD connection."""

import math

from .common import CadError


def dimension_line_offset(start, end, position, orientation):
    """Signed perpendicular distance in view mm. Automatic text can slide along the dimension line."""
    dx, dy = position[0] - start[0], position[1] - start[1]
    if orientation == "horizontal":
        return dy
    if orientation == "vertical":
        return dx
    vx, vy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(vx, vy)
    if not length:
        raise ValueError("Совпадающие опоры не определяют направление параллельного размера.")
    return (vx / length) * dy - (vy / length) * dx


def is_number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def is_point(value):
    return isinstance(value, (list, tuple)) and len(value) == 2 and all(map(is_number, value))


def number(value, name):
    if not is_number(value):
        raise CadError("invalid_number", "Требуется конечное число.", {"field": name})
    return float(value)


def point(value, name):
    if not is_point(value):
        raise CadError("invalid_point", "Требуются две конечные координаты.", {"field": name})
    return list(map(float, value))


def arc_geometry(start, through, end):
    """Circumcentre and traversal for the unique arc through three ordered points."""
    ux, uy = (a - b for a, b in zip(through, start))
    vx, vy = (a - b for a, b in zip(end, start))
    scale = max(abs(ux), abs(uy), abs(vx), abs(vy))
    if not scale or not math.isfinite(scale):
        raise CadError("invalid_arc", "Точки не определяют конечную дугу.")
    ux, uy, vx, vy = (a / scale for a in (ux, uy, vx, vy))
    cross = ux * vy - uy * vx
    if abs(cross) <= 1e-12 * math.hypot(ux, uy) * math.hypot(vx, vy):
        raise CadError("invalid_arc", "Совпадающие или коллинеарные точки не определяют дугу.")
    uu, vv = ux * ux + uy * uy, vx * vx + vy * vy
    dx = scale * ((uu * vy - vv * uy) / (2 * cross))
    dy = scale * ((ux * vv - vx * uu) / (2 * cross))
    center = [start[0] + dx, start[1] + dy]
    radius = math.hypot(dx, dy)
    if not is_point(center) or not is_number(radius) or radius <= 0:
        raise CadError("invalid_arc", "Центр или радиус дуги выходит за предел чисел.")
    return {"center": center, "radius": radius, "ccw": cross > 0}


def arc_contains(arc, sample, tolerance):
    """Measure membership on the observed bounded arc. None means unusable readback."""
    if not isinstance(arc, dict) or not is_point(sample):
        return None
    center, start, end = (arc.get(k) for k in ("center", "start", "end"))
    radius, ccw = arc.get("radius"), arc.get("ccw")
    if not all(map(is_point, (center, start, end))) or not is_number(radius) or radius <= 0 or type(ccw) is not bool:
        return None
    if start == end or any(abs(math.dist(center, p) - radius) > tolerance for p in (start, end)):
        return None
    if abs(math.dist(center, sample) - radius) > tolerance:
        return False
    if min(math.dist(sample, p) for p in (start, end)) <= tolerance:
        return True
    def angle(p):
        return math.atan2(p[1] - center[1], p[0] - center[0])
    theta = angle(start)
    sign = 1 if ccw else -1
    return (sign * (angle(sample) - theta)) % math.tau <= (sign * (angle(end) - theta)) % math.tau


def _endpoints(curve):
    kind = curve.get("native_type")
    if kind in ("line", "arc"):
        ends = (curve.get("start"), curve.get("end"))
    elif kind == "spline" and isinstance(curve.get("points"), list) and len(curve["points"]) >= 3:
        ends = (curve["points"][0], curve["points"][-1])
    else:
        return None
    return ends if all(map(is_point, ends)) else None


def _chain(edges, tolerance):
    ends = [_endpoints(edge) for edge in edges]
    if not ends or any(p is None for p in ends):
        return None
    for first, second in (ends[0], ends[0][::-1]):
        vertices = [first, second]
        for left, right in ends[1:]:
            if math.dist(vertices[-1], left) <= tolerance:
                vertices.append(right)
            elif math.dist(vertices[-1], right) <= tolerance:
                vertices.append(left)
            else:
                break
        else:
            if math.dist(vertices[-1], first) <= tolerance:
                return vertices[:-1]
    return None


def closed_loop(edges, tolerance=1e-7):
    if not isinstance(edges, list) or not edges or not all(isinstance(e, dict) for e in edges):
        return False
    if len(edges) == 1 and edges[0].get("native_type") == "circle":
        return is_point(edges[0].get("center")) and is_number(edges[0].get("radius")) and edges[0]["radius"] > 0
    return _chain(edges, tolerance) is not None


def _segment_distance(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    length = math.hypot(dx, dy)
    if not length:
        return math.dist(p, a)
    ux, uy = dx / length, dy / length
    along = max(0.0, min(length, (p[0] - a[0]) * ux + (p[1] - a[1]) * uy))
    return math.hypot(p[0] - a[0] - along * ux, p[1] - a[1] - along * uy)


def _intersect(a, b, c, d, tol):
    if min(_segment_distance(p, x, y) for p, x, y in ((a,c,d),(b,c,d),(c,a,b),(d,a,b))) <= tol:
        return True
    def side(p, x, y):
        return (y[0]-x[0])*(p[1]-x[1]) - (y[1]-x[1])*(p[0]-x[0])
    return (side(a,c,d) > 0) != (side(b,c,d) > 0) and (side(c,a,b) > 0) != (side(d,a,b) > 0)


def _shape(edges, tol):
    if not closed_loop(edges, tol):
        return None
    if edges[0]["native_type"] == "circle":
        return {"center": edges[0]["center"], "radius": edges[0]["radius"]}
    if not all(e["native_type"] == "line" for e in edges):
        return None
    vertices = _chain(edges, tol)
    if len(vertices) < 3:
        return None
    segments = list(zip(vertices, vertices[1:] + vertices[:1]))
    x0, y0 = vertices[0]
    twice_area = sum((a[0] - x0) * (b[1] - y0) - (b[0] - x0) * (a[1] - y0) for a, b in segments)
    if not math.isfinite(twice_area) or abs(twice_area) <= tol * sum(math.dist(a, b) for a, b in segments):
        return None
    for i, (a, b) in enumerate(segments):
        if math.dist(a, b) <= tol:
            return None
        # Non-neighbouring edges of a simple loop may never intersect.
        for j in range(i + 2, len(segments)):
            if (i, j) != (0, len(segments) - 1) and _intersect(a, b, *segments[j], tol):
                return None
    return {"segments": segments}


def _inside(p, shape, tol):
    if "radius" in shape:
        offset = math.dist(p, shape["center"]) - shape["radius"]
        return None if abs(offset) <= tol else offset < 0
    inside = False
    for a, b in shape["segments"]:
        if _segment_distance(p, a, b) <= tol:
            return None
        if (a[1] > p[1]) != (b[1] > p[1]):
            crossing_x = a[0] + (p[1] - a[1]) / (b[1] - a[1]) * (b[0] - a[0])
            if p[0] < crossing_x:
                inside = not inside
    return inside


def _boundaries_meet(a, b, tol):
    if "radius" in a and "radius" in b:
        d = math.dist(a["center"], b["center"])
        return abs(a["radius"] - b["radius"]) - tol <= d <= a["radius"] + b["radius"] + tol
    if "radius" in b:
        a, b = b, a
    if "radius" in a:
        c, r = a["center"], a["radius"]
        return any(_segment_distance(c, x, y) <= r + tol and max(math.dist(c, x), math.dist(c, y)) >= r - tol
                   for x, y in b["segments"])
    return any(_intersect(x, y, u, v, tol) for x, y in a["segments"] for u, v in b["segments"])


def circular_segment(outer):
    """Circle segment bounded by one measured arc and its closing chord."""
    if (len(outer) == 2 and all(isinstance(edge, dict) for edge in outer)
            and {edge.get("native_type") for edge in outer} == {"line", "arc"}):
        return next(edge for edge in outer if edge["native_type"] == "arc")
    return None


def classifiable_loops(outer, islands):
    return (all(edge.get("native_type") in ("circle", "line") for loop in [outer, *islands] for edge in loop)
            or (not islands and circular_segment(outer) is not None))


def _in_circular_segment(sample, outer, arc, tol):
    if not closed_loop(outer, tol) or arc_contains(arc, arc.get("start"), tol) is not True:
        return None
    a, b, center, radius = (arc[key] for key in ("start", "end", "center", "radius"))
    chord = math.dist(a, b)
    if chord <= tol:
        return None
    # A CCW arc from A to B bounds the part of the disk to the right of
    # the directed chord AB. This also holds for arcs greater than 180°.
    nx, ny = (b[1] - a[1]) / chord, (a[0] - b[0]) / chord
    side = ((sample[0]-a[0])*nx + (sample[1]-a[1])*ny) * (1 if arc["ccw"] else -1)
    radial = math.dist(sample, center) - radius
    if side < -tol or radial > tol:
        return False
    if side <= tol or radial >= -tol:
        return None
    return True


def material_at(sample, outer, islands, tolerance=1e-7):
    """Classify a point by observed simple circular/polygonal loops and nesting parity.

    On a boundary, across intersecting loops, or with missing spline/arc geometry,
    return None. A seed, planned coordinates, or pixels cannot stand in for a loop.
    """
    if not is_point(sample) or not isinstance(outer, list) or not isinstance(islands, list):
        return None
    arc = circular_segment(outer)
    if arc is not None and not islands:
        return _in_circular_segment(sample, outer, arc, tolerance)
    shapes = [_shape(edges, tolerance) for edges in [outer, *islands]]
    if any(s is None for s in shapes):
        return None
    for i, s in enumerate(shapes[1:], 1):
        if any(_boundaries_meet(s, other, tolerance) for other in shapes[:i]):
            return None
        test = (s["center"][0] + s["radius"], s["center"][1]) if "radius" in s else s["segments"][0][0]
        if _inside(test, shapes[0], tolerance) is not True:
            return None
    memberships = [_inside(sample, s, tolerance) for s in shapes]
    if None in memberships:
        return None
    return memberships[0] and sum(memberships[1:]) % 2 == 0
