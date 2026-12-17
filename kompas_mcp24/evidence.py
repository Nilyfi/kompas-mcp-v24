"""Independent readback grading. Expected values never fill a gap in an observation."""

import math
from itertools import combinations

from .common import CadError
from .geometry import arc_contains, is_number, is_point
from .native_hatch import boundaries_match
from . import tool_registry


READERS = ("api", "ui_properties", "image")
SCOPE_FIELDS = ("revision", "document_id", "instance", "view", "frame", "object_ref")
VISUAL = {"appearance", "visible_axes", "visible", "screen_bounds"}
POINT_FIELDS = {"start", "end", "center", "position", "tip", "shelf", "seed", "hatch_base"}
NUMERIC_FIELDS = POINT_FIELDS | {"through", "radius", "nominal_value", "angle_deg", "spacing_mm",
                                "points", "semi_axis_lengths", "material_probes", "boundary_loops",
                                "raw_step", "raw_angle_deg", "line_offset_mm"}


def allowed_readers(prop):
    return READERS if prop in VISUAL else READERS[:2]


def property_unit(prop, kind=None):
    contract = tool_registry.comparison(kind, prop, None) if kind else None
    if contract and contract[0]:
        return contract[0]
    if prop in ("angle_deg", "raw_angle_deg"):
        return "deg"
    if prop == "raw_step":
        return None  # the SDK field is a step or a dimensionless scale depending on its style
    if prop in NUMERIC_FIELDS:
        return "mm"
    return None


def default_tolerance(prop):
    if prop in ("angle_deg", "raw_angle_deg"):
        return 0.01
    return 0.001 if prop in NUMERIC_FIELDS else 0.0


def _within(error, tolerance):
    return error <= tolerance or math.isclose(error, tolerance, rel_tol=1e-12)


def _loop(value):
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
        return None
    # A closed boundary can be enumerated from either end and from any edge.
    # Distinct edge refs give a unique smallest first edge.
    if len(set(value)) != len(value):
        return None
    start = value.index(min(value))
    cycle = value[start:] + value[:start]
    return min(tuple(cycle), tuple(cycle[:1] + cycle[:0:-1]))


def _islands(value):
    if not isinstance(value, list):
        return None
    cycles = [_loop(v) for v in value]
    return sorted(cycles) if all(c is not None for c in cycles) else None


def _structured_difference(a,b):
    if isinstance(a,dict) and isinstance(b,dict) and a.keys() == b.keys():
        return max((_structured_difference(a[k],b[k]) for k in a), default=0)
    if isinstance(a,list) and isinstance(b,list) and len(a) == len(b):
        if is_point(a) and is_point(b):
            return math.dist(a,b)
        return max((_structured_difference(x,y) for x,y in zip(a,b)),default=0)
    if is_number(a) and is_number(b):
        return abs(a-b)
    return 0 if type(a) is type(b) and a == b else math.inf


def _difference(prop, a, b, kind=None):
    """Return a physical distance, or infinity for a categorical difference."""
    if prop in ("outer", "islands"):
        normalize = _loop if prop == "outer" else _islands
        first, second = normalize(a), normalize(b)
        return 0 if first is not None and first == second else math.inf
    if prop in ("axes", "visible_axes"):
        if all(isinstance(v, list) and all(isinstance(x, str) for x in v) for v in (a,b)):
            return 0 if sorted(a) == sorted(b) else math.inf
        return math.inf
    if prop == "points":
        if not all(isinstance(v,list) for v in (a,b)) or len(a) != len(b):
            return math.inf
        return max((_difference("center", x, y) for x, y in zip(a,b)), default=0)
    if prop in POINT_FIELDS:
        return math.dist(a,b) if is_point(a) and is_point(b) else math.inf
    if is_number(a) and is_number(b):
        if prop == "angle_deg" or (kind in tool_registry.operations() and prop.endswith("_deg")):
            # Hatch lines are undirected, text and designation shelves have a direction.
            period = 180 if kind in (None,"hatch") else 360
            return abs(math.remainder(a % period - b % period, period))
        return abs(a-b)
    if (kind in tool_registry.operations() or prop == "semi_axis_lengths") and isinstance(a,(dict,list)):
        return _structured_difference(a,b)
    return 0 if type(a) is type(b) and a == b else math.inf


def _uncertainty(prop, row, kind=None):
    step = row.get("precision", 0)
    if not is_number(step) or step < 0:
        return None
    contract = tool_registry.comparison(kind,prop,row.get("observed")) if kind else None
    if prop not in NUMERIC_FIELDS and not (contract and contract[1]):
        return 0
    if row["channel"] == "ui_properties" and "precision" not in row:
        return None
    # Half a display increment per coordinate; Euclidean checks combine both axes.
    return step / 2 * (math.sqrt(2) if prop in POINT_FIELDS | {"points", "through", "material_probes"} else 1)


def _assess(prop, expected, row, tolerance, permitted, kind=None):
    channel = row.get("channel")
    if channel not in permitted:
        return "partial", "channel_not_admissible"
    if not isinstance(row.get("evidence_ref"), str) or not row["evidence_ref"].strip():
        return "partial", "missing_evidence_ref"
    if row.get("observed") is None:
        return "partial", "not_observed"
    if row.get("complete") is False or row.get("status") in ("partial", "unknown", "unreadable"):
        return "partial", "incomplete_readback"
    if channel == "ui_properties" and (row.get("reselected") is not True or not row.get("field")):
        return "partial", "panel_not_bound_to_reselected_object"
    if "units" in row and row["units"] != property_unit(prop,kind):
        return "partial", "incompatible_units"
    if row.get("phase") not in (None, "post_selection", "post_commit", "post_command", "readback",
                                "snapshot", "post_open", "reopen"):
        return "partial", "no_completed_observation"
    uncertainty = _uncertainty(prop, row, kind)
    if uncertainty is None:
        return "partial", "unknown_precision"
    value = row["observed"]
    if prop == "boundary_loops":
        if boundaries_match(expected, value, tolerance - uncertainty):
            return "verified", "matching_boundary_geometry"
        if boundaries_match(expected, value, tolerance + uncertainty):
            return "partial", "display_resolution"
        return "mismatch", "different_boundary_geometry"
    if prop == "through":
        result = arc_contains(value, expected, tolerance)
        if result is None:
            return "partial", "incomplete_arc_readback"
        if uncertainty and uncertainty > tolerance:
            return "partial", "display_resolution"
        return ("verified", "point_on_arc") if result else ("mismatch", "point_outside_arc")
    if (is_number(expected) and not is_number(value) or prop in POINT_FIELDS and not is_point(value)
            or type(expected) is bool and type(value) is not bool
            or isinstance(expected, str) and not isinstance(value, str)
            or isinstance(expected, list) and not isinstance(value, list)):
        return "partial", "invalid_readback_type"
    distance = _difference(prop, expected, value, kind)
    if _within(distance + uncertainty, tolerance):
        return "verified", "within_tolerance"
    if not _within(distance, tolerance + uncertainty):
        return "mismatch", "outside_tolerance"
    return "partial", "display_resolution"


def _compare_arc_readings(a, b, tol):
    if math.dist(a["center"], b["center"]) > tol or abs(a["radius"] - b["radius"]) > tol:
        return False
    left, right = (b["start"],b["end"]) if a["ccw"] == b["ccw"] else (b["end"],b["start"])
    return math.dist(a["start"], left) <= tol and math.dist(a["end"], right) <= tol


def _conflict(prop, a, b, tol, kind=None):
    # A disagreement within one channel is instability too. Repeated reads never
    # gain independent-channel weight; the report keeps both measurements.
    for scope in SCOPE_FIELDS:
        if scope in a and scope in b and a[scope] != b[scope]:
            return True
    allowance = tol + _uncertainty(prop,a,kind) + _uncertainty(prop,b,kind)
    if prop == "boundary_loops":
        return not boundaries_match(a["observed"], b["observed"], allowance)
    if prop == "through":
        return not _compare_arc_readings(a["observed"], b["observed"], allowance)
    return not _within(_difference(prop, a["observed"], b["observed"],kind), allowance)


def _status(statuses):
    for status in ("conflict", "mismatch", "partial"):
        if status in statuses:
            return status
    return "verified" if statuses else "partial"


def _probe_report(targets, observations, tolerance, allowed):
    """A missing groove readback is a gap even when every other sample is correct."""
    samples = {}
    channels = []
    measured = []
    for target in targets:
        key = target["id"]
        extracted = []
        for row in observations:
            actual = row.get("observed")
            matches = [p for p in actual if isinstance(p, dict) and p.get("id") == key] if isinstance(actual, list) else []
            sample = matches[0] if len(matches) == 1 else {}
            for prop, field in (("center", "point"), ("filled", "filled")):
                reading = {**row, "property": prop, "observed": sample.get(field), "probe": key}
                if field == "filled":
                    reading.pop("units", None)
                extracted.append(reading)
        expected = {"center": target["point"], "filled": target["filled"]}
        sample_report = evaluate(expected, list(expected), extracted, {"center": tolerance},
                                 readers={prop: allowed for prop in expected})
        facts = sample_report["properties"]
        samples[key] = {"status": sample_report["status"], "point": facts["center"], "filled": facts["filled"]}
        channels.extend(channel for fact in facts.values() for channel in fact["channels"])
        if sample_report["status"] == "verified":
            measured.append({"id": key, "point": facts["center"]["observed"], "filled": facts["filled"]["observed"]})
    status = _status({s["status"] for s in samples.values()})
    return {"property": "material_probes", "expected": targets, "observed": measured if status == "verified" else None,
            "tolerance": tolerance, "status": status, "samples": samples,
            "observations": observations, "channels": list(dict.fromkeys(channels))}


def evaluate(expected, required, observations, tolerances=None, *, readers=None):
    """Grade every required property separately, retaining raw readings and provenance."""
    if not isinstance(expected, dict) or not isinstance(required, (list,tuple)) or not isinstance(observations, list):
        raise CadError("invalid_evidence", "Ожидания, список свойств или наблюдения имеют неверный формат.")
    tolerances = {} if tolerances is None else tolerances
    if not isinstance(tolerances, dict) or any(not is_number(t) or t < 0 for t in tolerances.values()):
        raise CadError("invalid_tolerance", "Допуск должен быть конечным неотрицательным числом.")
    properties = {}
    scopes = {name: [] for name in SCOPE_FIELDS}
    for prop in required:
        if not isinstance(prop, str):
            raise CadError("invalid_evidence", "Имя обязательного свойства должно быть строкой.")
        allowed = allowed_readers(prop)
        if readers is not None:
            allowed = [c for c in allowed if c in readers.get(prop, [])]
        target = expected.get(prop)
        tol = tolerances.get(prop, default_tolerance(prop))
        selected = [row for row in observations if isinstance(row, dict) and row.get("property") == prop]
        if prop == "material_probes" and isinstance(target, list):
            if not all(isinstance(t, dict) and isinstance(t.get("id"), str) and is_point(t.get("point"))
                       and type(t.get("filled")) is bool for t in target):
                raise CadError("invalid_probe", "Неверный ожидаемый формат контрольных точек.")
            properties[prop] = _probe_report(target, selected, tol, allowed)
            for sample in properties[prop]["samples"].values():
                for value in (sample["point"], sample["filled"]):
                    for reading in value["observations"]:
                        if reading["status"] in ("verified", "mismatch"):
                            for name, distinct in scopes.items():
                                if name in reading and reading[name] not in distinct:
                                    distinct.append(reading[name])
            continue
        readings = []
        usable = []
        for row in selected:
            status, reason = _assess(prop, target, row, tol, allowed, expected.get("native_type")) if target is not None else ("partial", "no_expectation")
            reading = {**row, "status":status, "reason":reason}
            readings.append(reading)
            if status in ("verified", "mismatch") or reason == "display_resolution":
                usable.append(reading)
        statuses = {r["status"] for r in usable}
        if any(_conflict(prop, a,b,tol,expected.get("native_type")) for a,b in combinations(usable,2)):
            status = "conflict"
        elif "mismatch" in statuses:
            status = "mismatch"
        elif "verified" in statuses:
            status = "verified"
        else:
            status = "partial"
        chosen = min((r for r in usable if r["status"] == status),
                     key=lambda r: _uncertainty(prop, r, expected.get("native_type")), default=None)
        representative = chosen["observed"] if chosen is not None else None
        by_artifact = {}
        for reading in usable:
            by_artifact.setdefault(reading["evidence_ref"], reading["channel"])
            for name, distinct in scopes.items():
                if name in reading and reading[name] not in distinct:
                    distinct.append(reading[name])
        properties[prop] = {
            "property":prop, "expected":target, "observed":representative, "status":status,
            "tolerance":tol, "precision": chosen.get("precision", 0) if chosen else None,
            "channels":list(dict.fromkeys(by_artifact.values())),
            "observations":readings,
        }
    conflicting_scope = {name: values for name, values in scopes.items() if len(values) > 1}
    status = "conflict" if conflicting_scope else _status({p["status"] for p in properties.values()})
    return {"status": status, "properties": properties, "scope_conflicts": conflicting_scope}


def _interval_status(distance, uncertainty, tolerance):
    if _within(distance + uncertainty, tolerance):
        return "verified"
    return "partial" if _within(distance, tolerance + uncertainty) else "mismatch"


def evaluate_relation(relation, objects):
    """Compare projections from independently read and verified points in each view."""
    rows = []
    for measurement in relation["measurements"]:
        obj = objects.get(measurement["target"], {})
        props = obj.get("properties", {})
        p = props.get(measurement["property"])
        precision = obj.get("precision", {}).get(measurement["property"], 0)
        actual, uncertainty, status = None, None, "partial"
        if is_point(p) and is_number(precision) and precision >= 0:
            axis = measurement["axis"]
            scale = measurement.get("mm_per_native_unit", 1.0)
            actual = sum((v-origin)*direction for v, origin, direction in zip(p, measurement["origin"], axis)) * scale
            # Each rounded coordinate can move by half of the display step.
            uncertainty = (precision/2) * sum(abs(direction) for direction in axis) * abs(scale)
            if is_number(actual) and is_number(uncertainty):
                status = _interval_status(abs(actual-relation["expected_mm"]), uncertainty, relation["tolerance_mm"])
            else:
                actual = uncertainty = None
        rows.append({**measurement, "observed_mm":actual, "uncertainty_mm":uncertainty, "status":status})
    statuses = {row["status"] for row in rows}
    for a, b in combinations((row for row in rows if is_number(row["observed_mm"])), 2):
        statuses.add(_interval_status(abs(a["observed_mm"] - b["observed_mm"]),
                                      a["uncertainty_mm"] + b["uncertainty_mm"], relation["tolerance_mm"]))
    status = _status(statuses)
    return {"id":relation["id"], "status":status, "expected_mm":relation["expected_mm"],
            "tolerance_mm":relation["tolerance_mm"], "measurements":rows}
