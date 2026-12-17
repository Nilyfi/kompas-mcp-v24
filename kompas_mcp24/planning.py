"""Compile a versioned drawing plan without opening a CAD document."""

import copy
import heapq
import math

from .common import CadError
from .evidence import NUMERIC_FIELDS, POINT_FIELDS, READERS, allowed_readers, default_tolerance
from .geometry import arc_geometry, classifiable_loops, closed_loop, dimension_line_offset, material_at, number, point
from .logical_views import project_region, projection_for, resolve_logical_views
from .native_hatch import BOUNDARY_FIELDS, normalize as normalize_hatch_boundaries
from .dimension_label import normalize as normalize_dimension_label
from . import tool_registry
from .detail_geometry import (DIMENSION_LAYOUT_FIELDS, FREE_CENTER_FIELDS, HEAD_FIELDS, dimension_heads,
                              normalize_dimension_layout, normalize_free_center)


def _error(code, message, **details):
    raise CadError(code, message, details)


def _fields(obj, allowed, field):
    if not isinstance(obj, dict):
        _error("invalid_input", "Требуется объект JSON.", field=field)
    unknown = sorted(set(obj) - set(allowed), key=str)
    if unknown:
        _error("unknown_parameters", "Неизвестные параметры.", field=field, parameters=unknown)


def _name(value, field):
    if not isinstance(value, str) or not value.strip() or value != value.strip() or not value.isprintable():
        _error("invalid_name", "Требуется непустое однозначное имя.", field=field)
    return value


def _array(value, field):
    if not isinstance(value, list):
        _error("invalid_input", "Требуется список.", field=field)
    return value


def _names(value, field, nonempty=False):
    names = [_name(i, field) for i in _array(value,field)]
    if len(names) != len(set(names)) or (nonempty and not names):
        _error("invalid_list", "Список имён пуст или содержит повторы.", field=field)
    return names


def _positive(value, field):
    n = number(value, field)
    if n <= 0:
        _error("invalid_number", "Требуется положительное значение.", field=field)
    return n


def _tol(value, field):
    n = number(value, field)
    if n < 0:
        _error("invalid_tolerance", "Допуск должен быть неотрицательным.", field=field)
    return n


def _frame(value):
    if value not in ("view_mm", "sheet_mm"):
        _error("unknown_frame", "Укажите view_mm или sheet_mm.", frame=value)
    return value


def _views(metadata, payload):
    bindings = metadata.get("views", {})
    declared = payload.get("views", {})
    if not isinstance(bindings, dict) or not isinstance(declared, dict):
        _error("invalid_views", "Виды должны быть словарём именованных преобразований.")
    if bindings and any(k not in bindings or bindings[k] != v for k,v in declared.items()):
        _error("view_metadata_conflict", "Привязки плана расходятся с описанием документа.")
    result = {}
    for name, raw in (bindings or declared).items():
        _name(name, "view")
        if not isinstance(raw, dict):
            _error("invalid_view", "Нужно описание преобразования вида.", view=name)
        # Backend-specific descriptor fields are preserved as metadata only.
        result[name] = {**raw, "origin":point(raw.get("origin"), "origin"),
                        "scale":_positive(raw.get("scale"), "scale"),
                        "angle_deg":number(raw.get("angle_deg"), "angle_deg")}
    return result


PARAMS = {
    "line": {"start", "end", "x1", "y1", "x2", "y2", "style"},
    "circle": {"center", "radius", "style"},
    "arc": {"start", "through", "end", "style"},
    "spline": {"points", "style"},
    "center_mark": {"target", "axes"} | FREE_CENTER_FIELDS,
    "hatch": {"outer", "islands", "seed", "angle_deg", "spacing_mm", "probes"} | BOUNDARY_FIELDS,
    "position_leader": {"tip", "shelf", "text", "target"},
    "dimension": {"kind", "start", "end", "position", "orientation", "target", "dimension_label",
                  "center", "radius"} | DIMENSION_LAYOUT_FIELDS | HEAD_FIELDS.keys(),
}
META = {"id", "op", "params", "group", "view", "frame", "depends_on", "tolerances", "provenance", "feature_id"}


def _island_refs(value):
    return [([_name(v,"island")] if isinstance(v,str) else _names(v,"island",True))
            for v in _array(value,"islands")]


def _input_ops(payload, views):
    entries = [(row, {}) for row in _array(payload.get("operations", []), "operations")]
    groups = set()
    for group in _array(payload.get("groups", []), "groups"):
        _fields(group, {"id", "view", "frame", "operations"}, "group")
        name = _name(group.get("id"), "group.id")
        if name in groups:
            _error("duplicate_group", "Повтор имени группы.", group=name)
        groups.add(name)
        entries.extend((row,group) for row in _array(group.get("operations"), "group.operations"))
    if not entries:
        _error("empty_plan", "В плане нет операций.")
    result = {}
    for raw, group in entries:
        if not isinstance(raw,dict):
            _error("invalid_operation", "Операция должна быть объектом JSON.")
        key, kind = _name(raw.get("id"), "id"), _name(raw.get("op"), "op")
        if key in result:
            _error("duplicate_id", "Идентификатор операции повторяется.", operation=key)
        allowed = PARAMS.get(kind)
        if allowed is None and kind in tool_registry.operations():
            allowed = set(tool_registry.spec_for(kind)["parameters"])
        if allowed is None:
            _error("unsupported_operation", "Этот тип операции не поддерживается.", operation=key, op=kind)
        _fields(raw, META | allowed, key)
        inline = {k:v for k,v in raw.items() if k not in META}
        nested = raw.get("params", {})
        _fields(nested, allowed, key)
        if inline.keys() & nested.keys():
            _error("ambiguous_parameters", "Параметр указан дважды.", operation=key)
        p = {**inline, **nested}
        view = _name(raw.get("view",group.get("view",payload.get("view"))), "view")
        if view not in views:
            _error("unknown_view", "Вид отсутствует в метаданных.", operation=key, view=view)
        frame = _frame(raw.get("frame",group.get("frame",payload.get("frame"))))
        g = _name(raw.get("group",group.get("id", "default")), "group")
        if "id" in group and g != group["id"]:
            _error("group_conflict", "Имя группы операции расходится с её разделом.", operation=key)
        deps = _names(raw.get("depends_on", []), "depends_on")
        refs = []
        if "target" in p:
            refs.append(_name(p["target"], "target"))
        if kind == "hatch" and not BOUNDARY_FIELDS.intersection(p):
            p["outer"] = _names(p.get("outer"), "outer", True)
            p["islands"] = _island_refs(p.get("islands", []))
            refs.extend(p["outer"])
            refs.extend(x for ring in p["islands"] for x in ring)
            if len(set(refs)) != len(refs):
                _error("duplicate_boundary", "Граница повторяется внутри или между петлями.", operation=key)
        result[key] = {"id":key, "op":kind, "view":view, "frame":frame, "group":g, "params":p,
                       "refs":refs, "depends_on":list(dict.fromkeys([*deps, *refs])),
                       "tolerances":raw.get("tolerances", {})}
        if "feature_id" in raw:
            result[key]["feature_id"] = _name(raw["feature_id"], "feature_id")
        if "provenance" in raw:
            if not isinstance(raw["provenance"],dict):
                _error("invalid_provenance", "Источник операции должен быть объектом.", operation=key)
            result[key]["provenance"] = copy.deepcopy(raw["provenance"])
    return result


def _ordered(records):
    incoming = {}
    outgoing = {key:[] for key in records}
    order = {k:i for i,k in enumerate(records)}
    ready = []
    for key, row in records.items():
        incoming[key] = len(row["depends_on"])
        for dep in row["depends_on"]:
            if dep not in records:
                _error("unknown_reference", "Опора отсутствует в плане.", operation=key, target=dep)
            outgoing[dep].append(key)
        for ref in row["refs"]:
            if row["view"] != records[ref]["view"]:
                _error("cross_view_reference", "Геометрическая опора находится в другом виде.", operation=key, target=ref)
        if incoming[key] == 0:
            heapq.heappush(ready, (order[key],key))
    result = []
    while ready:
        _, key = heapq.heappop(ready)
        result.append(key)
        for other in outgoing[key]:
            incoming[other] -= 1
            if incoming[other] == 0:
                heapq.heappush(ready, (order[other],other))
    if len(result) != len(records):
        _error("dependency_cycle", "В графе есть цикл.", operations=[k for k,n in incoming.items() if n])
    return result


def _curve(kind, p, xy):
    if kind == "line" and any(k in p for k in ("x1","y1","x2","y2")):
        if "start" in p or "end" in p or not {"x1","y1","x2","y2"} <= p.keys():
            _error("ambiguous_line", "Укажите одну полную форму задания отрезка.")
        p = {**p, "start":[p["x1"],p["y1"]], "end":[p["x2"],p["y2"]]}
    if kind == "circle":
        params = {"center":xy.point(p.get("center"), "center"), "radius":xy.length(p.get("radius"),"radius")}
    elif kind == "spline":
        points = [xy.point(v,"points") for v in _array(p.get("points"), "points")]
        if len({tuple(v) for v in points}) < 3 or any(a == b for a,b in zip(points,points[1:])):
            _error("invalid_spline", "Нужны не менее трёх различных точек без соседних повторов.")
        params = {"points":points}
    else:
        params = {k:xy.point(p.get(k),k) for k in (("start","through","end") if kind == "arc" else ("start","end"))}
        if params["start"] == params["end"]:
            _error("degenerate_curve", "Начало и конец совпадают.")
        if kind == "arc":
            params.update(arc_geometry(params["start"], params["through"], params["end"]))
    if "style" in p:
        params["style"] = _name(p["style"], "style")
    return params


def _dimension(p, xy, done):
    aliases = {"radius":"radial", "diameter":"diametral", "diametric":"diametral"}
    kind = _name(p.get("kind"),"kind")
    kind = aliases.get(kind,kind)
    q = {"kind":kind, "position":xy.point(p.get("position"),"position")}
    if kind == "linear":
        _fields(p, {"kind","start","end","position","orientation","dimension_label"} | DIMENSION_LAYOUT_FIELDS | HEAD_FIELDS.keys(), "linear")
        q.update(dimension_heads(p))
        a, b = (xy.point(p.get(k),k) for k in ("start","end"))
        orient = xy.orientation(p.get("orientation","aligned"))
        nominal = {"horizontal":abs(a[0]-b[0]), "vertical":abs(a[1]-b[1]), "aligned":math.dist(a,b)}[orient]
        q.update(start=a,end=b,orientation=orient)
    elif kind == "radial" and "target" not in p:
        _fields(p, {"kind","center","radius","position","dimension_label"} | DIMENSION_LAYOUT_FIELDS, "radial")
        q.update(center=xy.point(p.get("center"), "center"), radius=xy.length(p.get("radius"), "radius"))
        nominal = q["radius"]
    elif kind in ("radial","diametral"):
        _fields(p, {"kind","target","position","dimension_label"} | DIMENSION_LAYOUT_FIELDS, kind)
        target = _name(p.get("target"),"target")
        host = done[target]
        if host["op"] not in ("arc","circle"):
            _error("wrong_target_type", "Опорой размера должна быть дуга или окружность.", target=target)
        q.update(target=target, center=host["params"]["center"], radius=host["params"]["radius"])
        nominal = q["radius"] * (2 if kind == "diametral" else 1)
    else:
        _error("unsupported_dimension", "Этот вид размера не поддерживается.", kind=kind)
    if "dimension_label" in p:
        q["dimension_label"] = normalize_dimension_label(p["dimension_label"])
    q.update(normalize_dimension_layout(p, xy, kind))
    expected = {"nominal_value":_positive(nominal, "nominal_value")}
    if kind == "linear" and q.get("dimension_layout", {}).get("text_placement") == "automatic":
        expected["line_offset_mm"] = dimension_line_offset(q["start"], q["end"], q["position"], q["orientation"])
    if kind == "radial" and "target" not in q:
        expected["has_base_object"] = False
    return q, expected


def _hatch(p, xy, done):
    def curves(ring):
        return [{"native_type":done[key]["op"], **done[key]["params"]} for key in ring]
    outer = curves(p["outer"])
    holes = [curves(ring) for ring in p["islands"]]
    loops = [outer,*holes]
    if not all(closed_loop(ring) for ring in loops):
        _error("open_boundary", "Внешняя или внутренняя петля не замкнута в указанном порядке.")
    seed = xy.point(p.get("seed"),"seed")
    measurable = classifiable_loops(outer, holes)
    fill = material_at(seed, outer, holes)
    if fill is False or (fill is None and measurable):
        _error("invalid_hatch_seed", "Точка выбора не находится однозначно в материале.")
    q = {"outer":p["outer"], "islands":p["islands"], "seed":seed,
         "angle_deg":xy.hatch_angle(p.get("angle_deg")),
         "spacing_mm":xy.length(p.get("spacing_mm"),"spacing_mm")}
    extra = {}
    if fill is None:
        # A backend needs a separate qualified containment observation for
        # an unsupported contour. A successful create alone cannot prove its seed.
        extra["seed_in_material"] = True
    if "probes" in p:
        probes, ids = [], set()
        for item in _array(p["probes"],"probes"):
            _fields(item, {"id","point","filled"}, "hatch.probes")
            key = _name(item.get("id"), "probe.id")
            if key in ids or type(item.get("filled")) is not bool:
                _error("invalid_probe", "Проверке нужны уникальное имя и логический признак заполнения.", probe=key)
            ids.add(key)
            location = xy.point(item.get("point"), "probe.point")
            actual = material_at(location,outer,holes)
            if (measurable or actual is not None) and actual is not item["filled"]:
                _error("inconsistent_probe", "Ожидаемое заполнение противоречит геометрии плана.", probe=key)
            probes.append({"id":key, "point":location, "filled":item["filled"]})
        if probes:
            q["probes"] = probes
            extra["material_probes"] = probes
    return q, extra


def _normalize(row, xy, done):
    kind, p = row["op"], row["params"]
    extra = {}
    typed = kind not in PARAMS and kind in tool_registry.operations()
    if typed:
        # A new free label uses the drafting font. Existing objects are edited separately,
        # and an explicit font or document text style always takes precedence.
        if kind == "drawing_text" and "font_name" not in p and "text_style" not in p:
            p = {"font_name": "GOST type AU", "italic": True, **p}
        q, extra = tool_registry.normalize(kind,p,xy)
    elif kind in ("line","circle","arc","spline"):
        q = _curve(kind,p,xy)
    elif kind == "center_mark" and "target" not in p:
        q, extra = normalize_free_center(p, xy)
    elif kind == "center_mark":
        _fields(p, {"target", "axes"}, "center_mark")
        target = _name(p.get("target"),"target")
        if done[target]["op"] != "circle":
            _error("wrong_target_type", "Для обозначения центра нужна окружность.", target=target)
        axes = _names(p.get("axes"),"axes",True)
        if set(axes) - {"horizontal","vertical"}:
            _error("invalid_axes", "Неизвестное направление оси.", axes=axes)
        q = {"target":target, "center":done[target]["params"]["center"], "axes":[xy.orientation(axis) for axis in axes]}
        extra["native_center_mark_or_circle_axes"] = True
    elif kind == "hatch":
        if BOUNDARY_FIELDS.intersection(p):
            q = normalize_hatch_boundaries(p, xy)
        else:
            q, extra = _hatch(p,xy,done)
    elif kind == "position_leader":
        q = {k:xy.point(p.get(k),k) for k in ("tip","shelf")}
        if q["tip"] == q["shelf"]:
            _error("invalid_leader", "Остриё и начало полки совпадают.")
        q["text"] = _name(p.get("text"), "text")
        if "target" in p:
            target = done[p["target"]]
            q["target"] = target["id"]
            contour = [{"native_type":target["op"], **target["params"]}]
            if not closed_loop(contour):
                _error("open_target", "Для проверки указателя нужен замкнутый контур детали.")
            if material_at(q["tip"], contour, []) is False:
                _error("tip_outside_target", "Остриё находится за пределами контура.")
            extra["tip_in_target"] = True
    else:
        q, extra = _dimension(p,xy,done)
    expected = {"native_type":kind, **extra} if typed else {
        "native_type":kind, **{k:v for k,v in q.items() if k not in ("seed","probes")}, **extra}
    # A measured sweep through the third point already proves the requested branch.
    # A centre-mark alternative may be implemented by a native circle with axes.
    omit = {"arc":{"ccw"}, "center_mark":{"native_type"}}.get(kind, set())
    if kind == "center_mark" and "target" not in p:
        omit = set()
    if kind == "dimension" and "line_offset_mm" in extra:
        omit = {"position"}  # An explicit position check can still require the exact measured text anchor.
    required = [k for k in expected if k not in omit]
    result = {k:v for k,v in row.items() if k not in ("refs","params","tolerances","frame")}
    return {**result, "frame":"view_mm", "params":q, "expected":expected, "required":required,
            "tolerances":row["tolerances"]}


def _checks(raw_checks, done):
    for obj in _array(raw_checks, "checks"):
        _fields(obj, {"target","properties","tolerances"}, "check")
        key = _name(obj.get("target"),"target")
        if key not in done:
            _error("unknown_reference", "Проверка относится к неизвестной операции.", target=key)
        row = done[key]
        props = _names(obj.get("properties"), "check.properties", True)
        unknown = set(props) - set(row["expected"])
        if unknown:
            _error("unknown_property", "Для свойств не определено ожидаемое значение.",
                   operation=key, properties=sorted(unknown))
        row["required"] = list(dict.fromkeys([*row["required"], *props]))
        if "tolerances" in obj:
            if not isinstance(row["tolerances"], dict) or not isinstance(obj["tolerances"],dict):
                _error("invalid_tolerance", "Допуски задаются по имени свойства.", operation=key)
            for prop, tol in obj["tolerances"].items():
                if prop in row["tolerances"] and row["tolerances"][prop] != tol:
                    _error("tolerance_conflict", "Для одного свойства заданы разные допуски.", operation=key, property=prop)
            row["tolerances"] = {**row["tolerances"], **obj["tolerances"]}


def _relations(raw_relations, done):
    result, ids = [], set()
    for raw in _array(raw_relations, "relations"):
        _fields(raw, {"id","feature_id","rule","measurements","expected_mm","tolerance_mm"}, "relation")
        key = _name(raw.get("id"),"relation.id")
        if key in ids or raw.get("rule") != "axial_distance":
            _error("invalid_relation", "Повтор идентификатора или неизвестное правило связи.", relation=key)
        ids.add(key)
        feature = _name(raw.get("feature_id"),"feature_id")
        measurements, views = [], set()
        for m in _array(raw.get("measurements"),"measurements"):
            _fields(m, {"target","property","origin","axis"}, "measurement")
            target, prop = _name(m.get("target"),"measurement.target"), _name(m.get("property"),"measurement.property")
            if target not in done or prop not in POINT_FIELDS or prop not in done[target]["expected"]:
                _error("invalid_relation_target", "В операции нет указанной точки для проекции.", target=target, property=prop)
            if "feature_id" in done[target] and done[target]["feature_id"] != feature:
                _error("feature_conflict", "Операция относится к другому элементу детали.", target=target)
            if done[target]["view"] in views:
                _error("duplicate_relation_view", "Изображения одной связи должны принадлежать различным видам.", target=target)
            views.add(done[target]["view"])
            axis = point(m.get("axis"),"axis")
            length = _positive(math.hypot(*axis), "axis.length")
            measurements.append({"target":target, "property":prop, "origin":point(m.get("origin"),"origin"),
                                 "axis":[v/length for v in axis]})
            if prop not in done[target]["required"]:
                done[target]["required"].append(prop)
        if len(views) < 2:
            _error("invalid_relation", "Для проверки проекций нужны не менее двух видов.", relation=key)
        result.append({"id":key, "feature_id":feature, "rule":"axial_distance", "measurements":measurements,
                       "expected_mm":number(raw.get("expected_mm"),"expected_mm"),
                       "tolerance_mm":_tol(raw.get("tolerance_mm", 0.001),"tolerance_mm")})
    return result


def _policy(policy):
    if policy is None:
        policy = {}
    if policy == "ui_only":
        policy = {"ui_only":True}
    _fields(policy, {"writers","readers","mode","ui_only"}, "policy")
    if "ui_only" in policy and type(policy["ui_only"]) is not bool:
        _error("invalid_policy", "ui_only должен быть логическим значением.")
    if "mode" in policy and policy["mode"] != "ui_only":
        _error("invalid_policy", "Неизвестный режим политики.")
    writers = _names(policy.get("writers",["api","ui"]),"writers")
    readers = _names(policy.get("readers",list(READERS)), "readers")
    if set(writers)-{"api","ui"} or set(readers)-set(READERS):
        _error("invalid_policy", "В политике указан неизвестный канал.")
    if policy.get("ui_only") or policy.get("mode") == "ui_only":
        writers = [c for c in writers if c != "api"]
        readers = [c for c in readers if c != "api"]
    return writers, readers


def _route(row, cap, policy, done, input_factor, logical_factor):
    required, custom = row["required"], row["tolerances"]
    _fields(custom, required, "tolerances")
    row["tolerances"] = {}
    for prop in required:
        contract = tool_registry.comparison(row["op"], prop, row["expected"].get(prop))
        value = contract[1] if contract else default_tolerance(prop)
        scale = logical_factor
        if prop in custom:
            value = _tol(custom[prop], prop)
            scale = input_factor
            if prop not in NUMERIC_FIELDS and not (contract and contract[1]) and value:
                _error("invalid_tolerance", "Для категориального свойства допустимо только точное сравнение.",
                       operation=row["id"], property=prop)
        if ((contract and contract[0] == "mm") or
                (not contract and prop in NUMERIC_FIELDS and prop not in ("angle_deg","raw_step","raw_angle_deg"))):
            value = number(value * scale, prop)
        row["tolerances"][prop] = value
    if not isinstance(cap,dict):
        cap = {}
    writers, readers = policy
    advertised = cap.get("readers", {})
    available = cap.get("writers", [])
    status = cap.get("status", "unspecified")
    variants = cap.get("variants", {})
    if not isinstance(variants,dict) or not isinstance(advertised,dict):
        _error("invalid_capabilities", "Неверное описание возможностей.", op=row["op"])
    variant_name = "boundary_loops" if "boundary_loops" in row["params"] else row["params"].get("kind")
    variant = variants.get(variant_name, {})
    if variant:
        if not isinstance(variant, dict) or not isinstance(variant.get("readers", {}), dict):
            _error("invalid_capabilities", "Неверное описание варианта операции.", op=row["op"])
        available = variant.get("writers", available)
        advertised = {**advertised, **variant.get("readers", {})}
        status = variant.get("status", status)
    if status in ("unsupported", "unavailable", "disabled"):
        available, advertised = [], {}
    if not isinstance(available, (list, tuple)) or any(not isinstance(v, (list, tuple)) for v in advertised.values()):
        _error("invalid_capabilities", "Каналы записи и чтения задаются списками.", op=row["op"])
    style = row["params"].get("style")
    if style is not None and "api_styles" in cap:
        standard = next((s for s in cap["api_styles"] if s.casefold() == style.casefold()), None)
        if standard is not None:
            row["params"]["style"] = row["expected"]["style"] = standard
        else:
            available = [channel for channel in available if channel != "api"]
            advertised = {**advertised, "style": [c for c in advertised.get("style", []) if c != "api"]}
    row["readers"] = {prop:[c for c in readers if c in allowed_readers(prop) and c in advertised.get(prop, [])]
                      for prop in required}
    if "probe_curve_types" in cap:
        supported = set(cap["probe_curve_types"])
        if "material_probes" in required:
            rings = [row["params"]["outer"], *row["params"]["islands"]]
            if any(done[key]["op"] not in supported for ring in rings for key in ring):
                row["readers"]["material_probes"] = []
        if "tip_in_target" in required and done[row["params"]["target"]]["op"] not in supported:
            row["readers"]["tip_in_target"] = []
    writer = next((c for c in writers if c in available),None)
    row["writer"] = None
    row["route_status"] = status
    issues = []
    for prop in required:
        if not row["readers"][prop]:
            issues.append({"code":"blocked_unverifiable", "operation":row["id"], "property":prop,
                           "message":"Нет разрешённого канала для обязательного свойства."})
    if writer is None:
        issues.append({"code":"blocked_unavailable", "operation":row["id"],
                       "message":"Нет разрешённого доступного способа построения."})
    blocked = [k for k in row["depends_on"] if done[k].get("status") != "ready"]
    if blocked:
        issues.append({"code":"blocked_dependency", "operation":row["id"], "depends_on":blocked,
                       "message":"Построение зависит от заблокированной операции."})
    if issues:
        row["status"] = issues[0]["code"]
    else:
        row.update(status="ready", writer=writer)
    return issues


def plan_sheet(metadata, requested=None):
    """Resolve a physical layout sheet. A view alone does not identify a sheet in a multi-sheet CDW."""
    sheets = metadata.get("sheets")
    if sheets is None and metadata.get("mode") == "offline":
        sheets = [{"number":1, "name":"Лист 1"}]  # existing single-sheet simulator documents
    if sheets is None:
        if requested is None and metadata.get("mode") not in ("kompas", "shared"):
            return None  # Detached/read-only planning, with no asserted sheet.
        raise CadError("sheet_unobservable", "Число листов документа не подтверждено.")
    if not isinstance(sheets, list) or len(sheets) != 1 or not isinstance(sheets[0], dict):
        raise CadError("unsupported_sheet_count", "Для построения нужен документ с одним подтверждённым листом.")
    sheet = sheets[0]
    number = sheet.get("number")
    if type(number) is not int or number != 1:
        raise CadError("sheet_unobservable", "Номер единственного физического листа не подтверждён.")
    if requested is not None:
        if isinstance(requested, str):
            matches = bool(requested.strip()) and requested in (str(number), sheet.get("name"))
        else:
            matches = type(requested) in (float, int) and requested == number
        if not matches:
            raise CadError("unknown_sheet", "Указанный лист отсутствует в документе.", {"sheet":requested})
    return number


def compile_plan(payload, metadata, capabilities, policy=None):
    """Return a dependency-ordered plan and every unobservable required property.

    Invalid schema, geometry, ambiguous legacy inputs and dangling references are
    structured CadErrors. Missing channels are returned with the usable independent
    operations, so a caller can continue another group.
    """
    if not all(isinstance(x, dict) for x in (payload,metadata,capabilities)):
        _error("invalid_input", "План, метаданные и возможности должны быть объектами JSON.")
    legacy_views = "views" in payload and not {"operations", "groups"} & payload.keys() and (
        "bindings" in payload or "bindings" in metadata)
    if "legacy" in payload or payload.get("format") == "legacy" or "main" in payload or "annotate" in payload or legacy_views:
        from .legacy import import_legacy
        # Region/layout metadata belongs to the import request, outside historical
        # JSON. It must not become part of the historical source's revision hash.
        layout = {k: payload[k] for k in ("logical_views", "region") if k in payload}
        legacy = {k: v for k, v in payload.items() if k not in layout}
        payload = {**import_legacy(legacy, metadata), **layout}
    _fields(payload, {"schema_version","version","units","sheet","view","views","frame","operations","groups",
                      "checks","relations","sources","source_revision","logical_views","region"}, "plan")
    version = payload.get("schema_version",payload.get("version",1))
    if (type(version) not in (str,int) or version not in (1,"1","1.0") or
            "version" in payload and "schema_version" in payload and payload["version"] != payload["schema_version"]):
        _error("unsupported_schema", "Неизвестная или противоречивая версия плана.", schema_version=version)
    if payload.get("units","mm") != "mm":
        _error("unsupported_units", "В первой версии размеры задаются в миллиметрах.", units=payload["units"])
    if "frame" in payload:
        _frame(payload["frame"])
    elif "frame" in metadata:
        payload = {**payload, "frame": _frame(metadata["frame"])}
    views = _views(metadata,payload)
    aliases = resolve_logical_views(views, metadata.get("logical_views", {}), payload.get("logical_views", {}))
    records = _input_ops(payload, {**views, **aliases})
    projections = {}
    def transform(name, frame):
        key = (name, frame)
        if key not in projections:
            projections[key] = projection_for(name, frame, views, aliases)
        return projections[key]

    done = {}
    for key in _ordered(records):
        row = records[key]
        done[key] = _normalize(row, transform(row["view"], row["frame"]), done)
    _checks(payload.get("checks",[]),done)
    relations = _relations(payload.get("relations",[]),done)
    for relation in relations:
        for measurement in relation["measurements"]:
            name = records[measurement["target"]]["view"]
            if name in aliases:
                local = transform(name, "view_mm")
                measurement.update(
                    origin=local.point(measurement["origin"], "measurement.origin"),
                    axis=local.direction(measurement["axis"]),
                    mm_per_native_unit=_positive(1 / local.factor, "measurement.mm_per_native_unit"),
                    logical_view=name, view=aliases[name]["native_view"],
                )
    selected = _policy(policy)
    issues = []
    for key, row in done.items():
        name = row["view"]
        source_frame = records[key]["frame"]
        input_factor = transform(name, source_frame).factor
        logical_factor = transform(name, "view_mm").factor
        issues.extend(_route(row, capabilities.get(row["op"]), selected, done, input_factor, logical_factor))
        if name in aliases:
            row.update(logical_view=name, source_frame=source_frame, view=aliases[name]["native_view"])
    statuses = {i["code"] for i in issues}
    status = next((s for s in ("blocked_unverifiable","blocked_unavailable","blocked_dependency") if s in statuses),"ready")
    sources = _array(payload.get("sources", []),"sources")
    for src in sources:
        if not isinstance(src,dict) or not isinstance(src.get("revision"),str) or not src["revision"].strip():
            _error("invalid_source", "Для каждого источника нужна редакция.")
    result = {"schema_version":1, "units":"mm", "views":copy.deepcopy(views), "sources":copy.deepcopy(sources),
              "operations":list(done.values()), "relations":relations, "issues":issues, "status":status}
    if aliases:
        result["logical_views"] = aliases
    if "region" in payload:
        result["region"] = project_region(payload["region"], views, aliases)
    if "source_revision" in payload:
        result["source_revision"] = _name(payload["source_revision"],"source_revision")
    if "sheet" in payload and payload["sheet"] is None:
        _error("invalid_sheet", "Укажите номер или имя листа.")
    sheet = plan_sheet(metadata, payload.get("sheet"))
    if sheet is not None:
        result["sheet"] = sheet
    return result
