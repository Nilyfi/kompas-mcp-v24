"""Revision fingerprints, scoped observations and logical object binding."""

import copy
from collections import Counter
from .native_hatch import BOUNDARY_FIELDS
import math
from graphlib import CycleError, TopologicalSorter

from .common import CadError, digest
from .evidence import evaluate, evaluate_relation, property_unit
from .tool_registry import operations


READERS = ("api", "ui_properties", "image")
WRITERS = ("api", "ui")


def annotation_summary(objects):
    """Count observed native objects in this selection. A primitive never implies an annotation."""
    dimensions, fonts, kinds = Counter(), Counter(), Counter()
    texts = unknown_fonts = arrows = view_arrows = 0
    for row in objects.values():
        p = row["properties"]
        kind = p.get("native_type")
        kinds[kind] += 1
        if kind == "dimension":
            dimensions[p.get("kind") or "unknown"] += 1
        elif kind in ("angular_dimension", "break_line_dimension"):
            dimensions[{"angular_dimension": "angular", "break_line_dimension": "break_line"}[kind]] += 1
        elif kind == "view_arrow":
            view_arrows += 1
        elif kind == "leader" and p.get("shelf_direction") == "none" and p.get("branches"):
            if p.get("arrow_type") in ("arrow", "open", "closed", "upper_half", "lower_half", "triangle_60", "triangle_90"):
                arrows += 1
        elif kind == "drawing_text":
            texts += 1
            runs = [r for line in (p.get("text_runs") or ()) for r in line] or [p]
            styles = {(r["font_name"], r["italic"]) for r in runs
                      if r.get("font_name") and type(r.get("italic")) is bool}
            fonts.update(styles)
            if any(not r.get("font_name") or type(r.get("italic")) is not bool for r in runs):
                unknown_fonts += 1
    return {"tolerances": kinds["tolerance"], "datum_bases": kinds["datum_base"], "macros": kinds["macro"],
            "dimensions": dict(sorted(dimensions.items())), "shelfless_arrow_leaders": arrows, "view_arrows": view_arrows,
            "drawing_texts": texts, "fonts_unobserved": unknown_fonts,
            "text_fonts": [{"font_name": name, "italic": italic, "objects": count}
                           for (name, italic), count in sorted(fonts.items())]}


def check_annotations(summary, expect, complete):
    """Compare the selection against the drawing brief, independently of any creation plan."""
    counts = {"drawing_texts", "shelfless_arrow_leaders", "view_arrows", "tolerances", "datum_bases", "macros"}
    error = "Укажите ожидаемые количества размеров и стрелок либо шрифт свободных надписей."
    if not isinstance(expect, dict) or not expect or expect.keys() - (counts | {"dimensions", "text_font"}):
        raise CadError("invalid_annotation_expect", error)
    observed = {}
    wanted = {}
    for key in counts & expect.keys():
        wanted[key], observed[key] = expect[key], summary[key]
    if "dimensions" in expect:
        dims = expect["dimensions"]
        allowed = {"linear", "radial", "diametral", "angular", "break_line"}
        if not isinstance(dims, dict) or not dims or dims.keys() - allowed:
            raise CadError("invalid_annotation_expect", "Проверьте виды штатных размеров.", {"kinds": sorted(allowed)})
        for kind, n in dims.items():
            key = "dimensions." + kind
            wanted[key], observed[key] = n, summary["dimensions"].get(kind, 0)
    if any(type(n) is not int or n < 0 for n in wanted.values()):
        raise CadError("invalid_annotation_expect", "Количество объектов должно быть целым неотрицательным числом.")
    differences = {k: {"expected": n, "observed": observed[k]} for k,n in wanted.items()
                   if observed[k] > n or (complete and observed[k] != n)}
    unknown = [] if complete else ["selection_incomplete"]
    if "text_font" in expect:
        font = expect["text_font"]
        if (not isinstance(font, dict) or set(font) != {"font_name", "italic"}
                or not isinstance(font["font_name"], str) or not font["font_name"].strip() or type(font["italic"]) is not bool):
            raise CadError("invalid_annotation_expect", "Для text_font укажите font_name и логическое italic.")
        if summary["fonts_unobserved"]:
            unknown.append("fonts_unobserved")
        if (complete and not summary["drawing_texts"]) or any(
                f["font_name"].casefold() != font["font_name"].casefold() or f["italic"] != font["italic"]
                for f in summary["text_fonts"]):
            differences["text_font"] = {"expected": font, "observed": summary["text_fonts"]}
    return {"status": "mismatch" if differences else "partial" if unknown else "verified",
            "expected": expect, "differences": differences, "unverified": unknown}


def policy_of(request=None, upper=None):
    if request is None:
        request = {}
    if request == "ui_only":
        request = {"ui_only": True}
    if not isinstance(request, dict):
        raise CadError("invalid_policy", "Политика чтения и записи должна быть объектом.")
    if (set(request) - {"writers", "readers", "mode", "ui_only"} or
            ("ui_only" in request and type(request["ui_only"]) is not bool) or
            ("mode" in request and request["mode"] != "ui_only")):
        raise CadError("invalid_policy", "Недопустимое поле или значение в политике каналов.")
    upper = upper or {"writers": WRITERS, "readers": READERS}
    result = dict(request)
    strict = request.get("ui_only") is True or request.get("mode") == "ui_only"
    for key in ("writers", "readers"):
        requested = request.get(key, upper[key])
        if not isinstance(requested, (list, tuple)) or not all(isinstance(c, str) for c in requested):
            raise CadError("invalid_policy", "Каналы в политике перечисляются списком строк.")
        allowed = WRITERS if key == "writers" else READERS
        if set(requested) - set(allowed) or len(set(requested)) != len(requested):
            raise CadError("invalid_policy", "В политике указан неизвестный или повторяющийся канал.")
        result[key] = [name for name in requested if name in upper[key] and (name != "api" or not strict)]
    return result


def document_policy(metadata, upper=None):
    """Both document-level restrictions apply before choosing an opener or reader."""
    policy = policy_of(metadata.get("policy"), upper)
    if "ui_only" in metadata:
        return policy_of({"ui_only": metadata["ui_only"]}, policy)
    return policy


def scope(snapshot):
    # Warnings and evidence links may contain request IDs or localized diagnostic text.
    # Count / document state / view transforms are significant even when all refs still exist.
    keys = ("objects", "complete", "inventory_complete", "views", "sheets", "document_uid", "instance", "path", "modified",
            "changed", "change_stamp", "document_stamp", "active_view", "active_document",
            "state_stamp", "revision_marker", "scope_fingerprint", "coverage_localized", "unobserved_refs")
    return {key: snapshot[key] for key in keys if key in snapshot}


def read_snapshot(backend, descriptor, policy):
    if "api" in policy["readers"]:
        reader, channel = backend.snapshot, "api"
    elif "ui_properties" in policy["readers"] and callable(getattr(backend, "snapshot_ui", None)):
        reader, channel = backend.snapshot_ui, "ui_properties"
    else:
        raise CadError("ui_unavailable", "Недоступно разрешённое чтение состава и состояния участка.")
    return normalize_snapshot(reader(descriptor), descriptor, channel)


def normalize_snapshot(snap, descriptor, channel):
    """Normalize the same document evidence at both the MCP boundary and the native writer."""
    if not isinstance(snap, dict) or not isinstance(snap.get("objects"), dict):
        raise CadError("scope_unobservable", "Читатель не вернул перечень объектов.")
    for ref, obj in snap["objects"].items():
        if not isinstance(ref, str) or not isinstance(obj, dict) or not isinstance(obj.get("properties"), dict):
            raise CadError("scope_unobservable", "Неверный формат считанных свойств объекта.")
    for key in ("instance", "document_uid", "path"):
        if key in snap and key in descriptor and snap[key] != descriptor[key]:
            raise CadError("stale_revision", "При чтении изменился выбранный документ.", {"field": key})
    listed = snap.get("complete") is True
    # A complete collection can have perfectly good references to unreadable geometry.
    # Only controlled offline fixtures may omit the separate geometry-coverage bit.
    covered = snap.get("scope_complete", descriptor["mode"] == "offline" and not snap.get("warnings"))
    return {**snap, "inventory_complete": listed, "complete": listed and covered is True,
            "scope_complete": listed and covered is True, "_channel": channel}


def compare_scope(old, new):
    before, after = old["objects"], new["objects"]
    return {"added": sorted(after.keys() - before.keys()),
            "removed": sorted(before.keys() - after.keys()),
            "changed": sorted(k for k in before.keys() & after.keys() if before[k] != after[k])}


def views_observed(snap, views=None, *, except_target=None):
    """All objects in the operation's views must be observable, except its identified readback target."""
    if snap.get("complete") is True:
        return True
    missing = snap.get("unobserved_refs")
    if (snap.get("inventory_complete") is not True or snap.get("coverage_localized") is not True
            or not isinstance(missing, list) or not missing):
        return False
    declared = snap.get("views") or {}
    for ref in missing:
        record = snap["objects"].get(ref)
        if not record:
            return False
        if ref == except_target:
            continue
        if not views or record.get("view") not in declared or record["view"] in views:
            return False
    return True


def watched_views(plan, operations):
    """Include the supports and cross-view measurements used by this group."""
    graph = {o["id"]: set(o["depends_on"]) for o in plan["operations"]}
    for rel in plan.get("relations", []):
        members = {m["target"] for m in rel["measurements"]}
        for name in members:
            graph[name].update(members)
        for o in plan["operations"]:
            if o.get("feature_id") == rel["feature_id"]:
                graph[o["id"]].update(members)
    visited = set()
    queue = [op["id"] for op in operations]
    while queue:
        name = queue.pop()
        if name not in visited:
            visited.add(name)
            queue.extend(graph[name] - visited)
    return {op["view"] for op in plan["operations"] if op["id"] in visited}


def context_changed(old, new, *, written_scale=None):
    # The modified flag may legitimately flip on first write. Identity and view geometry may not.
    if any(old.get(k) != new.get(k) for k in ("instance", "document_uid", "path", "views",
                                               "active_view", "active_document")):
        return True
    if old.get("sheets") == new.get("sheets"):
        return False
    if written_scale is not None and old.get("source") == new.get("source") == "kompas_api7":
        from .native_layout import same_layout_after_scale_evaluation
        return not same_layout_after_scale_evaluation(old.get("sheets"), new.get("sheets"), written_scale)
    return True


def verified_bindings(state):
    return {logical: record["ref"] for logical, record in state["known"].items()
            if record.get("status") == "verified" and record.get("ref")}


def reference_value(value, bindings):
    if isinstance(value, list):
        return [reference_value(item, bindings) for item in value]
    return bindings.get(value, value) if isinstance(value, str) else value


def expectations(op, bindings):
    return {name: reference_value(value, bindings) if name in {"target", "outer", "islands"} else value
            for name, value in op["expected"].items()}


def ui_observations(receipt, ref, op, policy, step_revision, observed_revision):
    if not receipt or receipt.get("phase") != "post_selection" or receipt.get("object_ref") != ref:
        return []
    observations = receipt.get("observations", [])
    if not isinstance(observations, list):
        return []
    result = []
    for item in observations:
        if not isinstance(item, dict):
            continue
        name, channel = item.get("property"), item.get("channel")
        if (not isinstance(name, str) or channel not in ("ui_properties", "image")
                or channel not in policy["readers"] or channel not in op["readers"].get(name, ())
                or not isinstance(item.get("evidence_ref"), str) or not item["evidence_ref"].strip()
                or "observed" not in item):
            continue
        expected_scope = {key: receipt.get(key) for key in ("document_id", "instance", "view", "object_ref")}
        expected_scope.update(operation=op["id"], phase="post_selection", frame="view_mm")
        if any(item.get(key, value) != value or receipt.get(key, value) != value
               for key, value in expected_scope.items()):
            continue
        # The ticket may predate creation; a supplied measurement revision may not.
        if "revision" in item and item["revision"] != observed_revision:
            continue
        unit = property_unit(name,op["op"])
        # Units belong to the measured property. A receipt may omit them when
        # it uses the tool's documented view-mm/degree defaults.
        if ("units" in item and item["units"] != unit) or (unit and receipt.get("units", unit) != unit):
            continue
        after = {**item, "field": item.get("field", receipt.get("field")),
                 "reselected": item.get("reselected", receipt.get("reselected")),
                 **expected_scope, "revision": observed_revision, "step_revision": step_revision}
        if unit is not None:
            after["units"] = unit
        if channel == "ui_properties" and (after["reselected"] is not True or not after["field"]):
            continue
        if after not in result:
            result.append(after)
    return result


def measure(state, op, ref, snap, policy, extra=(), bindings=None):
    obj = snap["objects"].get(ref, {})
    values = obj.get("properties", {})
    channel = snap["_channel"]
    readings = []
    if obj.get("view") == op["view"]:
        for name, value in values.items():
            if name not in op["readers"] or channel not in op["readers"][name] or channel not in policy["readers"]:
                continue
            # A UI inventory of a live document proves scope. Its panel values require a
            # separately attributed post-selection observation. The offline adapter models it.
            if channel != "api" and state["descriptor"]["mode"] != "offline":
                continue
            reading = {"property": name, "observed": value, "channel": channel, "object_ref": ref,
                       "document_id":state["id"], "instance":state["descriptor"]["instance"],
                       "revision":state["revision"], "view":op["view"], "frame":"view_mm", "phase":"readback",
                       "evidence_ref": f'{state["id"]}/{state["revision"]}/{ref}/{name}',
                       "source": "simulated" if state["descriptor"]["mode"] == "offline" else "native_snapshot"}
            unit = property_unit(name,op["op"])
            if unit is not None:
                reading["units"] = unit
            if channel == "ui_properties":
                reading.update(reselected=True, field=name, precision=0, phase="post_selection")
            readings.append(reading)
        readings.extend(item for item in extra if item.get("revision") == state["revision"]
                        and item.get("document_id") == state["id"] and item.get("object_ref") == ref
                        and item.get("view") == op["view"] and item.get("channel") in policy["readers"]
                        and item.get("channel") in op["readers"].get(item.get("property"), []))
    if bindings is None:
        bindings = verified_bindings(state) if {"target", "outer", "islands"}.intersection(op["expected"]) else {}
    observed = evaluate(expectations(op, bindings), op["required"], readings, op.get("tolerances"))
    return {**observed, "observations": readings}


def can_read_missing_with_ui(op, verification, policy):
    if verification["status"] != "partial":
        return False
    for name in op["required"]:
        if verification["properties"].get(name, {}).get("status") != "verified":
            if set(op["readers"].get(name, [])) & set(policy["readers"]) & {"ui_properties", "image"}:
                return True
    return False


def refresh(state, snap):
    previous = state.get("snapshot")
    signature = digest(scope(snap))
    changed = state.get("fingerprint") != signature
    if changed:
        if previous:
            delta = compare_scope(previous, snap)
            touched = set(delta["removed"] + delta["changed"])
            dirty = {name for name, entry in state["known"].items()
                     if entry.get("ref") in touched or entry.get("ui_evidence")}
            if context_changed(previous, snap):
                dirty.update(state["known"])
            else:
                dirty.update(name for name, entry in state["known"].items()
                             if not views_observed(snap, {entry["op"]["view"]}))
            while True:
                propagated = {name for name, entry in state["known"].items()
                              if dirty.intersection(entry["op"]["depends_on"])}
                if not propagated - dirty:
                    break
                dirty.update(propagated)
            for logical in dirty:
                record = state["known"][logical]
                if record.get("ref"):
                    record["status"] = "stale"
                    record["ui_evidence"] = []
        state["sequence"] += 1
        state["fingerprint"] = signature
        state["revision"] = digest([state["id"], state["descriptor"]["instance"], state["sequence"], signature])
    state["snapshot"] = snap
    return changed


def report_relations(state, plan, report):
    relations = {}
    for relation in plan.get("relations", []):
        facts = {}
        participants = {m.get("target") for m in relation.get("measurements", [])}
        for logical in participants:
            item = report.get(logical, {})
            if item.get("status") != "verified":
                continue
            props = {name: field["observed"] for name, field in item["verification"]["properties"].items()
                     if field.get("status") == "verified"}
            precision = {name: field.get("precision") for name, field in item["verification"]["properties"].items()
                         if field.get("status") == "verified"}
            facts[logical] = {"properties": props, "precision": precision}
        result = evaluate_relation(relation, facts)
        if any(report.get(key, {}).get("status") == "stale" for key in participants):
            result = {"status": "stale", "current": result}
        relations[relation["id"]] = result
    return relations


def pending_relations(op, plan, relations):
    pending = []
    for relation in plan.get("relations", []):
        members = {m["target"] for m in relation["measurements"]}
        if op["id"] in members or relations[relation["id"]]["status"] == "verified":
            continue
        if members.intersection(op["depends_on"]) or op.get("feature_id") == relation["feature_id"]:
            pending.append(relation["id"])
    return pending


def _support_links(properties, resolve):
    """Transform actual API references only. Never reinterpret labels or branch coordinates."""
    result = dict(properties)
    if properties.get("base_ref") is not None:
        result["base_ref"] = resolve(properties["base_ref"])
    if "branch_base_refs" in properties:
        result["branch_base_refs"] = [resolve(ref) if ref is not None else None
                                      for ref in properties["branch_base_refs"]]
    if properties.get("native_type") == "tolerance" and "branches" in properties:
        result["branches"] = [{**branch, "base_ref": resolve(branch["base_ref"])}
                              if branch.get("base_ref") is not None else branch
                              for branch in properties["branches"]]
    return result


def rebind(records, snap):
    """Recover only unique observed matches. Refs are local to one opening."""
    output = {name: {**copy.deepcopy(old), "ref": None, "ui_evidence": [], "status": "unbound"}
              for name, old in records.items()}
    graph = {k: list(v["op"]["depends_on"]) for k, v in records.items()}
    # A recorded native support may not be an explicit construction dependency.
    # Establish its unique owner in the *old* opening before comparing new refs.
    owners_by_ref = {}
    for name, old in records.items():
        ref = old.get("ref")
        if ref:
            owners_by_ref[ref] = name if ref not in owners_by_ref else None
    blocked = set()
    for name, old in records.items():
        links = []
        _support_links((old.get("object") or {}).get("properties", {}), links.append)
        for ref in links:
            owner = owners_by_ref.get(ref)
            if owner is None:
                blocked.add(name)
            elif owner not in graph[name]:
                graph[name].append(owner)
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError:
        return output
    by_ref, owners = {}, {}
    for logical in order:
        if logical not in records:
            continue
        original = records[logical]
        entry = output[logical]
        if original.get("status") != "verified":
            entry["status"] = "stale" if original.get("ref") else original.get("status", "unbound")
            continue
        old = original.get("object")
        if not old or not original.get("ref") or not views_observed(snap, {old.get("view")}):
            continue
        if logical in blocked or any(not output.get(parent, {}).get("ref") for parent in graph[logical]):
            entry["status"] = "blocked_dependency"
            continue
        properties = old.get("properties", {})
        shape = any(keys <= properties.keys() for keys in (
            {"center", "radius"}, {"start", "end"}, {"points"}, {"tip", "shelf"},
            {"outer", "islands"}, {"target", "axes"}, {"target", "position"}))
        if ("boundary_loops" in original["op"].get("params", {}) and properties.get("native_type") == "hatch"
                and properties.get("area_hatch") is True and properties.get("boundary_loops")
                and BOUNDARY_FIELDS <= properties.keys()):
            shape = True
        if properties.get("native_type") in operations():
            fields = set(original["op"].get("required", [])) - {"native_type"}
            shape = shape or bool(fields and fields <= properties.keys())
        if not old.get("stable_id") and not (shape and properties.get("native_type")):
            continue
        try:
            expected = {k: rebound_reference(v, by_ref) if k in ("target", "outer", "islands") else v
                        for k, v in properties.items()}
            expected = _support_links(expected, by_ref.__getitem__)
        except (KeyError, TypeError):
            entry["status"] = "blocked_dependency"
            continue
        candidates = [ref for ref, obj in snap["objects"].items() if obj.get("view") == old.get("view")
                      and obj.get("properties") == expected
                      and (not old.get("stable_id") or old["stable_id"] == obj.get("stable_id"))]
        entry["candidates"] = candidates
        if len(candidates) != 1:
            if candidates:
                entry["status"] = "ambiguous"
            continue
        ref = candidates[0]
        if ref in owners:
            previous = owners[ref]
            output[previous].update(status="ambiguous", ref=None)
            by_ref.pop(records[previous]["ref"], None)
            entry["status"] = "ambiguous"
            continue
        entry.update(ref=ref, object=snap["objects"][ref], status="rebound")
        owners[ref] = logical
        by_ref[original["ref"]] = ref
    for logical in order:
        if logical in output and output[logical].get("ref") and any(
                not output.get(parent, {}).get("ref") for parent in graph[logical]):
            output[logical].update(status="blocked_dependency", ref=None)
    return {name: output[name] for name in order if name in output}


def rebound_reference(value, bindings):
    if isinstance(value, list):
        return [rebound_reference(v, bindings) for v in value]
    return bindings[value]


def normalize_region(region, views):
    if not isinstance(region, dict) or region.get("view") not in views:
        raise CadError("invalid_region", "Укажите существующий вид участка.")
    bounds = region.get("bounds")
    if bounds is None:
        bounds = [region.get(k) for k in ("x_min", "y_min", "x_max", "y_max")]
    if (not isinstance(bounds, (list, tuple)) or len(bounds) != 4 or
            not all(isinstance(v, (float, int)) and not isinstance(v, bool) and math.isfinite(v) for v in bounds)
            or bounds[0] >= bounds[2] or bounds[1] >= bounds[3]):
        raise CadError("invalid_region", "Нужны четыре конечные координаты непустого прямоугольника.")
    result = {"view": region["view"], "bounds": list(bounds)}
    if "quality" in region:
        if region["quality"] not in ("preview", "native"):
            raise CadError("invalid_region", "Для качества растра выберите preview или native.")
        result["quality"] = region["quality"]
    if "fallback" in region:
        if region["fallback"] != "document_content" or result.get("quality") != "native":
            raise CadError("invalid_region", "Для полного содержимого при обрезке КОМПАСом укажите quality=native и fallback=document_content.")
        result["fallback"] = "document_content"
    return result
