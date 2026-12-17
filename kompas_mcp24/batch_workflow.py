"""One durable write intent and one independent readback for a private drawing group."""

from collections import Counter

from .common import CadError
from .journal import unresolved
from .workflow_observations import compare_scope, context_changed, measure, policy_of, views_observed


KINDS = {"line", "arc", "circle", "contour", "axis_line", "center_mark", "dimension",
         "angular_dimension", "break_line_dimension", "rectangle", "tolerance", "drawing_text", "leader", "datum_base"}


def validate(flow, state, spec, group):
    desc = state["descriptor"]
    if (flow.backend.mode != "shared" or desc.get("mode") != "shared" or desc.get("visible") is not False
            or desc.get("shared_document") is not False or desc.get("read_only") is not False
            or not callable(getattr(flow.backend, "create_batch_checked", None))):
        raise CadError("batch_unavailable", "Для пакетной записи нужен собственный скрытый CDW в режиме shared.")
    policy = policy_of(spec["policy"], state["policy"])
    if "api" not in policy["writers"] or "api" not in policy["readers"]:
        raise CadError("batch_unavailable", "Для пакетной записи нужно разрешить запись и чтение через API.")
    plan = spec["plan"]
    if plan["relations"]:
        raise CadError("batch_unsupported", "Для пакетной записи нужен план без межвидовых зависимостей.")
    for op in plan["operations"]:
        if op["group"] != group:
            continue
        if (op["op"] not in KINDS or op["depends_on"] or op.get("status") != "ready" or op.get("writer") != "api"
                or any("api" not in op["readers"][field] for field in op["required"])):
            raise CadError("batch_unsupported", "Группа должна содержать независимые примитивы с проверкой через API.",
                           {"operation": op["id"], "kind": op["op"]})


def require_new(flow, state, run):
    if unresolved(state):
        raise CadError("recovery_required", "Перед новой пакетной записью нужно сверить незавершённое построение.")
    for op in flow._selected(state, run):
        if not flow._may_create(state["known"].get(op["id"]), op):
            raise CadError("conflicting_binding", "Имя пакетной операции уже связано с построением.",
                           {"operation": op["id"]})


def response(state, key):
    run = state["runs"][key]
    operations = list(run["results"].values())
    counts = dict(Counter(item["status"] for item in operations))
    return {"document_id": state["id"], "plan_id": run["plan_id"], "group": run["group"], "batch": True,
            "mode": "shared", "revision": state["revision"], "operations": operations, "counts": counts,
            "status": next(iter(counts)) if len(counts) == 1 else "partial", **run.get("readback", {})}


def pending_result(flow, state, intent, reason):
    run = state["runs"][intent["key"]]
    attempted = intent.get("receipt", {}).get("attempted")
    for i, op in enumerate(flow._selected(state, run)):
        status = "not_applied" if attempted is not None and i >= attempted else "unknown"
        run["results"][op["id"]] = {"id": op["id"], "write_status": status, "status": status, "reason": reason}
    run["readback"] = {"readback_pending": True, "reason": reason}
    run["last_revision"] = state["revision"]
    flow.journal.save(state, "batch_readback_pending", {"key": intent["key"], "reason": reason})
    return response(state, intent["key"])


def apply(flow, state, key, before):
    run = state["runs"][key]
    if run.get("finished"):
        return response(state, key)
    if state.get("intent"):
        # A previous dispatch can only be observed, never replayed.
        return reconcile(flow, state, state["intent"], before)
    ops = flow._selected(state, run)
    require_new(flow, state, run)
    flow._available()
    flow.control.publish(document=state["descriptor"]["path"], operation=run["group"],
                         state=f"Пакетная запись через API, объектов {len(ops)}", owner=state["id"])
    intent = {"batch": True, "key": key, "before": before}
    state["intent"] = intent
    flow.journal.save(state, "batch_write_intent", {"key": key, "count": len(ops), "revision": state["revision"]})
    try:
        intent["receipt"] = flow.backend.create_batch_checked(
            state["descriptor"], ops, state["fingerprint"], flow._available)
    except Exception as exc:
        receipt = {"refs": {}, "error": getattr(exc, "code", type(exc).__name__), "message": str(exc)}
        if isinstance(exc, CadError) and exc.details.get("write_status") == "not_applied":
            receipt["attempted"] = 0
        intent["receipt"] = receipt
    flow.journal.save(state, "batch_writer_returned", {"key": key, "references": len(intent["receipt"]["refs"])})
    try:
        after = flow._read(state, state["plans"][run["plan_id"]]["policy"])
    except Exception as exc:
        return pending_result(flow, state, intent, getattr(exc, "code", "post_read_unavailable"))
    return reconcile(flow, state, intent, after)


def observed_neighbors(snap, views, created):
    if views_observed(snap, views):
        return True
    missing = snap.get("unobserved_refs")
    if not (snap.get("inventory_complete") and snap.get("coverage_localized") and isinstance(missing, list) and missing):
        return False
    declared = snap.get("views", {})
    for ref in missing:
        row = snap["objects"].get(ref)
        if not row or row.get("view") not in declared or (ref not in created and row["view"] in views):
            return False
    return True


def reconcile(flow, state, intent, after):
    key, before = intent["key"], intent["before"]
    run = state["runs"][key]
    ops = flow._selected(state, run)
    receipt = intent.get("receipt", {})
    refs = receipt.get("refs", {})
    attempted = receipt.get("attempted")
    flow._refresh(state, after)
    views = {op["view"] for op in ops}
    if (after["_channel"] != "api" or not views_observed(before, views)
            or not observed_neighbors(after, views, set(refs.values()))):
        return pending_result(flow, state, intent, "scope_unobservable")

    delta = compare_scope(before, after)
    added, reported = set(delta["added"]), set(refs.values())
    policy = policy_of(state["plans"][run["plan_id"]]["policy"], state["policy"])
    scales = {after.get("views", {}).get(op["view"], {}).get("scale") for op in ops if op["id"] in refs}
    moved = context_changed(before, after, written_scale=scales.pop() if len(scales) == 1 else None)
    conflict = bool(moved or delta["removed"] or delta["changed"] or added != reported
                    or len(refs) != len(reported))
    for index, op in enumerate(ops):
        name, ref = op["id"], refs.get(op["id"])
        entry = {"id": name, "write_status": "unknown", "status": "unknown"}
        if attempted is not None and index >= attempted:
            entry.update(write_status="not_applied", status="not_applied", reason=receipt.get("error", "not_started"))
        elif conflict:
            entry.update(reason="unattributed_group_delta")
        elif ref is not None and after["objects"][ref]["view"] == op["view"]:
            verification = measure(state, op, ref, after, policy, bindings={})
            status = verification["status"]
            entry.update(ref=ref, write_status="applied", status=status)
            if status != "verified":
                entry["property_status"] = {k: v["status"] for k, v in verification["properties"].items()
                                            if v["status"] != "verified"}
            state["known"][name] = {"op": op, "ref": ref, "object": after["objects"][ref], "status": status}
        else:
            # A missing receipt cannot prove whether an Add ran or identify a new native object.
            entry["reason"] = receipt.get("error", "missing_writer_receipt")
        if entry["write_status"] == "unknown":
            state["known"][name] = {"op": op, "status": "unknown", "run": key}
        run["results"][name] = entry
    run["last_revision"] = state["revision"]
    run["finished"] = True
    run["readback"] = {"source": after.get("source", "api"), "scope_complete": after.get("complete") is True,
                       "added_count": len(added), "returned_ref_count": len(refs)}
    if conflict:
        run["readback"]["unexpected_delta"] = {"added": sorted(added - reported), "missing": sorted(reported - added),
                                               "changed": delta["changed"], "removed": delta["removed"],
                                               "context_changed": moved}
    if receipt.get("error"):
        run["readback"]["writer_error"] = {k: receipt[k] for k in ("error", "message") if k in receipt}
    state["intent"] = None
    result = response(state, key)
    flow.journal.save(state, "batch_readback", {"key": key, "counts": result["counts"], **run["readback"]})
    return result
