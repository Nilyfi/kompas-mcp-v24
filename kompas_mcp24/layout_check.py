"""Compare sheet-space bounding rectangles returned by KOMPAS API7."""

import math

from .common import CadError
from .geometry import is_number, is_point
from .logical_views import Projection, SHEET


def valid_box(value):
    return (isinstance(value, (tuple, list)) and len(value) == 4
            and all(map(is_number, value)) and value[0] <= value[2] and value[1] <= value[3])


def validate_request(object_refs, clearance_mm, max_neighbors):
    if (not isinstance(object_refs, (list, tuple)) or not 1 <= len(object_refs) <= 20
            or not all(isinstance(ref, str) and ref.strip() for ref in object_refs)
            or len(set(object_refs)) != len(object_refs)):
        raise CadError("invalid_argument", "Укажите от 1 до 20 разных object_refs из cad_inspect.")
    if not is_number(clearance_mm) or clearance_mm < 0:
        raise CadError("invalid_argument", "clearance_mm должен быть конечным неотрицательным числом.")
    if type(max_neighbors) is not int or not 0 <= max_neighbors <= 100:
        raise CadError("invalid_argument", "max_neighbors должен быть целым числом от 0 до 100.")


def read_scope(snapshot, object_refs):
    sheets = snapshot.get("sheets")
    if not isinstance(sheets, list) or len(sheets) != 1 or sheets[0].get("number") != 1:
        raise CadError("layout_unavailable", "Для сравнения габаритов нужен один подтверждённый лист CDW.")
    missing = [ref for ref in object_refs if ref not in snapshot["objects"]]
    if missing:
        raise CadError("unknown_object_ref", "Эти ссылки отсутствуют в свежем перечне объектов CDW.",
                       {"object_refs": missing, "inventory_complete": snapshot["inventory_complete"]})
    candidates = {}
    refs_by_view = {}
    for ref, row in snapshot["objects"].items():
        if row["properties"].get("native_type") == "coordinate_system_origin" and ref not in object_refs:
            continue  # Built-in coordinate origin, not drawing ink.
        candidates[ref] = row
        refs_by_view.setdefault(row["view"], []).append(ref)
    return candidates, refs_by_view


def transform_box(box, view, *, to_sheet=False):
    """Return the envelope of all four corners under the observed view transform."""
    origin, scale, angle = (view.get(key) for key in ("origin", "scale", "angle_deg"))
    if not is_point(origin) or not is_number(scale) or scale <= 0 or not is_number(angle):
        return None
    x0, y0, x1, y1 = box
    vertices = ((x0, y0), (x1, y0), (x1, y1), (x0, y1))
    try:
        projection = Projection(view, SHEET) if to_sheet else Projection(SHEET, view)
        points = [projection.point(vertex, "bounds") for vertex in vertices]
    except CadError:
        return None
    xs, ys = zip(*points)
    return [min(xs), min(ys), max(xs), max(ys)]


def inspect_region(box, view_name, views, paper, margin):
    x0, y0, x1, y1 = box
    wanted = [x0-margin, y0-margin, x1+margin, y1+margin]
    if paper is not None:
        width, height = paper
        wanted = [max(0, wanted[0]), max(0, wanted[1]), min(width, wanted[2]), min(height, wanted[3])]
    if not valid_box(wanted) or wanted[0] == wanted[2] or wanted[1] == wanted[3]:
        return None
    # At a paper edge the envelope in a rotated view may expand outside the
    # sheet when transformed back for raster export. Try the system view there.
    system_view = next((name for name, view in views.items() if view.get("native_view") == 0), None)
    for name in dict.fromkeys((view_name, system_view)):
        if name is None:
            continue
        bounds = transform_box(wanted, views[name])
        if bounds is None or bounds[0] == bounds[2] or bounds[1] == bounds[3]:
            continue
        if paper is not None:
            footprint = transform_box(bounds, views[name], to_sheet=True)
            # The raster exporter evaluates angles separately. Leave room for
            # floating-point error when testing a rotated footprint at a sheet edge.
            inset = 1e-8 if views[name]["angle_deg"] % 360 else 0
            if (footprint is None or footprint[0] < inset or footprint[1] < inset
                    or footprint[2] > width - inset or footprint[3] > height - inset):
                continue
        return {"view": name, "bounds": bounds}
    return None


def gap(left, right):
    dx = max(0, left[0] - right[2], right[0] - left[2])
    dy = max(0, left[1] - right[3], right[1] - left[3])
    return math.hypot(dx, dy)


def summarize(snapshot, candidates, measured, object_refs, clearance_mm, max_neighbors):
    views = snapshot["views"]
    paper = snapshot["sheets"][0].get("layout", {}).get("paper_mm")
    if not is_point(paper) or min(paper) <= 0:
        paper = None
    boxes = {ref: box for ref, box in measured["boxes"].items() if ref in candidates and valid_box(box)}
    view_refs = measured["view_refs"]
    targets = {}
    margin = max(5., clearance_mm)
    for ref in object_refs:
        view = candidates[ref]["view"]
        box = boxes.get(ref)
        target = {"object_ref": ref, "view": view, "view_ref": view_refs.get(view),
                  "native_type": candidates[ref]["properties"].get("native_type"),
                  "status": "bounds_unavailable", "sheet_mm": box, "view_mm": None,
                  "region": None, "neighbors": [], "neighbor_stats": None}
        targets[ref] = target
        if box is None:
            continue
        neighbors = []
        for other, bounds in boxes.items():
            if other == ref:
                continue
            distance = gap(box, bounds)
            if distance <= clearance_mm:
                row = candidates[other]
                neighbors.append({"object_ref": other, "view": row["view"],
                                  "view_ref": view_refs.get(row["view"]),
                                  "native_type": row["properties"].get("native_type"),
                                  "sheet_mm": bounds, "gap_mm": distance,
                                  "relation": "intersects" if distance == 0 else "nearby"})
        neighbors.sort(key=lambda row: (row["gap_mm"], row["object_ref"]))
        intersections = sum(row["relation"] == "intersects" for row in neighbors)
        returned = neighbors[:max_neighbors]
        target.update(
            status="measured", view_mm=transform_box(box, views[view]),
            region=inspect_region(box, view, views, paper, margin), neighbors=returned,
            neighbor_stats={"candidates": len(candidates) - 1, "bounds_read": len(boxes) - 1,
                            "bounds_unavailable": len(candidates) - len(boxes),
                            "intersections": intersections, "nearby": len(neighbors) - intersections,
                            "matching": len(neighbors), "returned": len(returned),
                            "omitted": len(neighbors) - len(returned)},
        )
    complete = snapshot["inventory_complete"] and len(candidates) == len(boxes)
    return {"status": "measured" if complete else "partial", "sheet": 1,
            "bounds_source": "IKompasDocument2D1.GetObjectsGabarit",
            "clearance_mm": clearance_mm, "max_neighbors": max_neighbors, "region_margin_mm": margin,
            "inventory_complete": snapshot["inventory_complete"], "targets": targets,
            "bounds_stats": {"candidates": len(candidates), "read": len(boxes),
                             "unavailable": len(candidates) - len(boxes),
                             "excluded_coordinate_origins": len(snapshot["objects"]) - len(candidates)},
            "note": ("Пересечение включает касание и проверяется для габаритных прямоугольников. "
                     "Проверьте читаемость и видимость обозначений на PNG через cad_inspect. "
                     "view_mm охватывает четыре угла габарита листа в координатах вида.")}
