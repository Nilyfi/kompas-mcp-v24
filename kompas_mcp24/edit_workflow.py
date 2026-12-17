"""Checked, revision-bound corrections of existing native drawing objects."""

import copy

from . import dimension_label, tool_registry
from .common import CadError, digest
from .journal import unresolved
from .logical_views import Projection
from .workflow_observations import compare_scope, context_changed, measure, scope, verified_bindings, views_observed


def reserved_edit_keys(state):
    return sorted(set(state.get("edit_runs", {})) | set(state.get("reserved_edit_keys", ())))


def require_no_edit(state):
    if state.get("edit_intent"):
        raise CadError("recovery_required", "Сначала сверьте незавершённую правку по её прежнему ключу.")


def _inactive_fields(kind, inputs):
    fields = set()
    if kind in ("remote_element", "leader", "datum_base", "view_arrow", "cut_line"):
        if inputs.get("auto_sorted") is True:
            fields.add("text_on_shelf" if kind == "leader" else "text")
    if kind in ("remote_element", "view_arrow", "cut_line"):
        if inputs.get("auto_sheet") is True or inputs.get("auto_zone") is True:
            fields.add("additional_text")
    if kind == "leader" and inputs.get("parallel") is True:
        fields.add("branch_from_start")
    if kind == "drawing_text":
        if inputs.get("horizontal_format") == "none":
            fields.add("block_width_mm")
        if inputs.get("vertical_format") is False:
            fields.add("block_height_mm")
    if kind == "roughness":
        if inputs.get("shelf_direction") == "none":
            fields.update(("shelf", "arrow_type", "arrow_inside"))
        elif "shelf" in inputs:
            fields.add("angle_deg")
    if kind == "remote_element":
        form = inputs.get("form")
        if form == "circle":
            fields.update(("width", "height", "fillet_radius"))
        elif form in ("rectangle", "rounded_rectangle"):
            fields.update(("radius", "diameter", "through"))
            if form == "rounded_rectangle":
                fields.add("fillet_radius")
    if kind in ("angular_dimension", "break_line_dimension") and inputs.get("text_placement") != "shelf":
        fields.update(("shelf", "shelf_direction"))
    return fields


def _label_patch(properties, patch):
    before = properties.get("dimension_label")
    if not isinstance(before, dict):
        raise CadError("scope_unobservable", "Для частичной правки сначала прочитайте размерную надпись.",
                       {"fields": ["dimension_label"]})
    if not isinstance(patch, dict):
        return dimension_label.normalize(patch)
    label = {**before, **patch}
    if label.get("auto_nominal") is True and "nominal_text" not in patch:
        label.pop("nominal_text", None)
    if type(label.get("sign")) is int and label["sign"] <= 4 and "sign_font" not in patch:
        label.pop("sign_font", None)
    return dimension_label.normalize(label)


def _prepare(state, ref, kind, parameters, capabilities, entry):
    snap = state["snapshot"]
    target = snap["objects"].get(ref)
    if not target:
        raise CadError("unknown_target", "Укажите нативную ссылку на объект из свежего осмотра.")
    view, properties = target.get("view"), target["properties"]
    if properties.get("native_type") != kind:
        raise CadError("invalid_target", "Тип объекта не соответствует операции.",
                       {"native_type": properties.get("native_type"), "operation": kind})
    views = snap.get("views", state["descriptor"]["views"])
    if view not in views or not views_observed(snap, {view}, except_target=ref):
        raise CadError("scope_unobservable", "Нужно полностью прочитать состав объектов в выбранном виде.",
                       {"view": view, "warnings": snap.get("warnings", [])})
    provider, spec = entry
    fields = spec["parameters"].keys()
    if parameters.keys() - fields:
        raise CadError("unknown_parameters", "Проверьте редактируемые поля операции.",
                       {"fields": sorted(parameters.keys() - fields)})
    if kind == "drawing_text" and properties.get("is_text_mark") is not False:
        raise CadError("unsupported_edit", "Для API-правки нужно подтвердить обычный текст без связи с меткой.")
    if "edit_fields" in capabilities:
        if properties.get("type_number") != spec["type_number"]:
            raise CadError("unsupported_edit", "Для этой разновидности объекта локальная правка недоступна.")
        if not views_observed(snap, {view}):
            raise CadError("scope_unobservable", "Не удалось полностью прочитать объект перед правкой.")
        if kind == "dimension" and (parameters.get("kind", "linear") != "linear" or parameters.keys() == {"kind"}):
            raise CadError("unsupported_edit", "Укажите поля надписи или стрелок линейного размера.")
    if kind in ("dimension", "angular_dimension", "break_line_dimension") and "dimension_label" in parameters:
        parameters = {**parameters, "dimension_label": _label_patch(properties, parameters["dimension_label"])}
    merge = getattr(provider, "edit_parameters", None)
    observed = {name: properties[name] for name in spec["parameters"]
                if name in properties and "api" in capabilities["readers"].get(name, ())}
    merged = {**observed, **parameters}
    if (kind == "leader" and "branches" in parameters and "branch_from_start" not in parameters
            and isinstance(parameters["branches"], list) and "branch_from_start" in observed):
        length = len(parameters["branches"])
        starts = observed["branch_from_start"]
        merged["branch_from_start"] = starts[:length] + [True] * max(0, length - len(starts))
    inactive = _inactive_fields(kind, merged)
    if callable(merge):
        merged = merge(kind, copy.deepcopy(properties), copy.deepcopy(parameters))
    else:
        merged = {name: value for name, value in merged.items() if name not in inactive or name in parameters}
    if kind == "tolerance":
        canonical, expected = provider.prepare_value_edit(properties, parameters)
    else:
        canonical, expected = provider.normalize(kind, merged, Projection(views[view], views[view]))
    expected = {"native_type": kind, **expected}
    # A full-write provider opts in through its merge hook. Other providers receive
    # only addressed setters and their required companion fields.
    if callable(merge) and not spec.get("partial_edit"):
        write = canonical
    else:
        setters = set(parameters)
        if (kind == "drawing_text" and "text" in setters and parameters["text"] != properties.get("text")
                and "text_style" not in setters):
            # Assigning IText.Str recreates the components with the document defaults.
            # Reapply observed uniform settings after the assignment in the same native update.
            font_fields = provider.FONT_ATTRS.keys()
            unresolved = font_fields - properties.keys() - setters
            if unresolved and properties.get("text_runs"):
                raise CadError("unsupported_edit", "При замене всей надписи с разным оформлением задайте нужные значения смешанных полей.",
                               {"fields": sorted(unresolved)})
            setters.update(font_fields & canonical.keys())
        if kind == "leader" and setters & {"branches", "branch_from_start", "parallel"}:
            setters.update(("branches", "branch_from_start"))
        if kind == "roughness":
            setters.update(("position", "shelf"))
        if missing := parameters.keys() - canonical.keys():
            raise CadError("unsupported_edit", "Провайдер не подтвердил запись запрошенных полей.",
                           {"fields": sorted(missing)})
        write = {name: value for name, value in canonical.items() if name in setters}
    readers = capabilities["readers"]
    if missing := {name for name in expected if "api" not in readers.get(name, ())}:
        raise CadError("scope_unobservable", "Нет нативного чтения для проверки полей правки.",
                       {"fields": sorted(missing)})
    # Verify fields unaffected by normalization too, including layer and read-only
    # properties. Provider evidence can be derived from the edited geometry.
    inactive = _inactive_fields(kind, {**merged, **canonical})
    generated = set(spec.get("evidence_fields", ())) - {"has_base_object", "is_text_mark"}
    if kind == "tolerance":
        generated.clear()  # A value edit must preserve every branch, anchor, sign and base.
    if (kind == "dimension" and properties.get("dimension_layout", {}).get("text_placement") == "automatic"
            and "line_offset_mm" in properties):
        # The SDK slides automatic text along the dimension line as its length
        # changes. Preserve both supports, orientation, measured nominal and offset.
        generated.add("position")
        expected["line_offset_mm"] = properties["line_offset_mm"]
    if kind == "view_arrow" and parameters.keys() & {"start", "end"}:
        generated.add("end")
    preserve_runs = ()
    if kind == "drawing_text" and not (parameters.keys() & {"text", "text_style"}):
        preserve_runs = sorted(parameters.keys() & provider.FONT_ATTRS.keys())
        if not preserve_runs:
            generated.discard("text_runs")
    protected = {name: value for name, value in properties.items()
                 if name not in expected and name not in inactive and name not in generated}
    if "branch_base_refs" in protected and "branches" in write:
        length = len(write["branches"])
        bases = protected["branch_base_refs"]
        if len(bases) != len(properties["branches"]) or any(ref is not None for ref in bases[length:]):
            raise CadError("unsupported_edit", "Нельзя потерять привязку ветви при изменении числа ответвлений.")
        protected["branch_base_refs"] = bases[:length] + [None] * max(0, length - len(bases))
    tolerances = {name: contract[1] for name, value in expected.items()
                  if (contract := tool_registry.comparison(kind, name, value)) is not None}
    verification_op = {"view": view, "op": kind, "expected": expected, "required": list(expected),
                       "readers": {name: ["api"] for name in expected}, "tolerances": tolerances}
    return {"op": {**verification_op, "params": write}, "canonical": canonical, "protected": protected,
            "preserve_runs": preserve_runs,
            "inactive": sorted(inactive), "before": snap, "ref": ref}


def _observe(state, intent, snap, policy):
    ref, op = intent["ref"], intent["op"]
    result = measure(state, op, ref, snap, policy)
    properties = snap["objects"].get(ref, {}).get("properties", {})
    drift = sorted(name for name, value in intent["protected"].items()
                   if name not in properties or properties[name] != value)
    if excluded := intent.get("preserve_runs"):
        def fonts(rows):
            return [[{name: value for name, value in run.items() if name not in excluded} for run in line]
                    for line in rows] if rows is not None else None

        prior = intent["before"]["objects"][ref]["properties"].get("text_runs")
        if prior is None or fonts(prior) != fonts(properties.get("text_runs")):
            drift.append("text_runs")
    if drift:
        result["changed_unrequested_fields"] = drift
        result["status"] = "mismatch"
    return result


def _advance_plan(flow, state, intent, snap, policy):
    """Apply the verified correction to today's expectations without altering prior plans."""
    op, ref = intent["op"], intent["ref"]
    properties = intent["before"]["objects"][ref]["properties"]
    canonical, expected = intent["canonical"], op["expected"]
    fields = set(intent["patch"]) | {name for name, value in expected.items() if properties.get(name) != value}
    inactive = set(intent["inactive"])

    def corrected(previous):
        updated = copy.deepcopy(previous)
        for attr, values in (("params", canonical), ("expected", expected)):
            for name in inactive:
                updated[attr].pop(name, None)
            updated[attr].update({name: value for name, value in values.items() if name in fields})
        required = [name for name in previous["required"] if name in updated["expected"]]
        required.extend(name for name in expected if name in fields and name not in required)
        updated["required"] = required
        updated["readers"] = {name: op["readers"][name] if name in fields else previous["readers"][name]
                              for name in required}
        updated["tolerances"] = {name: op["tolerances"].get(name, 0) if name in fields
                                 else previous["tolerances"].get(name, 0) for name in required}
        return updated

    current_id = state["latest_plan"]
    current = state["plans"].get(current_id)
    changed = {}
    for name, record in state["known"].items():
        prior = record["op"]
        if record.get("ref") == ref and prior["view"] == op["view"] and prior["op"] == op["op"]:
            changed[name] = corrected(prior)
    if current and changed:
        spec = copy.deepcopy(current)
        for i, row in enumerate(spec["plan"]["operations"]):
            if row["id"] in changed and row["view"] == op["view"] and row["op"] == op["op"]:
                changed[row["id"]] = spec["plan"]["operations"][i] = corrected(row)
        new_id = digest([state["id"], spec])
        state["plans"][new_id] = spec
        state["latest_plan"] = new_id
    for name, revised in changed.items():
        state["known"][name].update(op=revised, object=snap["objects"][ref], ui_evidence=[])
    if changed:
        flow._inspect_objects(state, snap, policy)


def _result(state, intent, status, write_status, **details):
    ref, op = intent["ref"], intent["op"]
    obj = state["snapshot"]["objects"].get(ref, {})
    return {"document_id": state["id"], "revision": state["revision"], "plan_id": state["latest_plan"],
            "object_ref": ref, "ref": ref, "operation": op["op"], "view": op["view"], "frame": "view_mm",
            "properties": obj.get("properties"), "status": status, "write_status": write_status, **details}


def reconcile_edit(flow, state, snap, policy):
    """Read back an existing intent. Reconciliation never calls a writer."""
    intent = state["edit_intent"]
    flow._refresh(state, snap)
    ref, before = intent["ref"], intent["before"]
    delta = compare_scope(before, snap)
    verification = _observe(state, intent, snap, policy)
    view = intent["op"]["view"]
    old_obj, obj = before["objects"][ref], snap["objects"].get(ref)
    same_identity = (obj is not None and obj.get("view") == view
                     and obj["properties"].get("native_type") == intent["op"]["op"]
                     and all(obj.get(name) == old_obj.get(name) for name in ("stable_id",))
                     and obj["properties"].get("type_number") == old_obj["properties"].get("type_number"))
    details = {"delta": delta, "verification": verification}
    if ref in snap.get("unobserved_refs", ()):
        details["warnings"] = [w for w in snap.get("warnings", ())
                               if isinstance(w, dict) and w.get("object_ref") == ref]
    if intent.get("error"):
        details["error"] = intent["error"]
        if "message" in intent:
            details["message"] = intent["message"]
            details["details"] = intent["details"]
    if intent.get("preflight_refused"):
        status, write = intent["error"], "not_applied"
    elif (intent.get("wrong_ref") or context_changed(before, snap)
          or before.get("document_ref") != snap.get("document_ref") or not same_identity
          or delta["added"] or delta["removed"] or set(delta["changed"]) - {ref}
          or (ref in snap.get("unobserved_refs", ()) and ref not in before.get("unobserved_refs", ()))
          or not views_observed(snap, {view}, except_target=ref)):
        status, write = "unknown", "unknown"
        details["reason"] = "scope_changed"
    elif verification["status"] == "verified" and (intent.get("no_op") or delta["changed"]):
        status, write = "verified", "not_applied" if intent.get("no_op") else "applied"
        if intent.get("no_op"):
            details["reason"] = "already_matches"
        _advance_plan(flow, state, intent, snap, policy)
    elif intent.get("confirmed") and verification["status"] == "mismatch":
        status, write = "mismatch", "applied" if delta["changed"] else "not_applied"
    elif intent.get("no_op"):
        status, write = "stale_revision", "not_applied"
    else:
        status, write = "unknown", "unknown"
        details["reason"] = "target_not_verified"
    result = _result(state, intent, status, write, **details)
    if write != "unknown":
        state["edit_runs"][intent["key"]]["result"] = result
        state["edit_intent"] = None
    flow.journal.save(state, "edit_readback", {"key": intent["key"], **result})
    return result


def _readback(flow, state, policy):
    try:
        snap = flow._read(state, policy)
    except Exception as exc:
        intent = state["edit_intent"]
        return _result(state, intent, "unknown", "unknown", reason="post_read_unavailable",
                       error=exc.code if isinstance(exc, CadError) else type(exc).__name__,
                       observed_phase="before_write")
    return reconcile_edit(flow, state, snap, policy)


def _take_fence(flow, state, intent):
    if flow.control is None or not state["descriptor"].get("shared_document"):
        return None
    ready = getattr(flow.backend, "prepare_edit", None)
    if ready is not None:
        ready(state["descriptor"])
    op = intent["op"]
    grant = {"document": state["descriptor"]["path"], "document_id": state["id"],
             "revision": state["revision"], "kind": "edit",
             "operation": f'Правка · {op["view"]} · {op["op"]} · {intent["ref"]}',
             "owner": digest([state["id"], "edit", intent["key"], intent["request"]])}
    requested = flow.control.request(**grant)
    return flow.control.take(requested["id"], **grant)


def _dispatch(flow, state, intent, policy):
    fence = None if intent.get("no_op") else _take_fence(flow, state, intent)
    dispatch = not intent.get("no_op")
    try:
        state["edit_intent"] = intent
        state.setdefault("edit_runs", {})[intent["key"]] = {"request": intent["request"]}
        flow.journal.save(state, "edit_intent", {"key": intent["key"], "object_ref": intent["ref"],
                                               "revision": state["revision"]})
        if not dispatch:
            return reconcile_edit(flow, state, state["snapshot"], policy)

        def guard():
            if flow.control is not None:
                flow.control.check(fence)

        try:
            ref = flow.backend.edit_checked(state["descriptor"], intent["ref"], intent["op"],
                                            verified_bindings(state), digest(scope(intent["before"])), guard)
            if ref != intent["ref"]:
                intent["wrong_ref"] = True
            else:
                intent["confirmed"] = True
            flow.journal.save(state, "edit_writer_returned", {"ref": ref})
        except Exception as exc:
            intent["error"] = exc.code if isinstance(exc, CadError) else type(exc).__name__
            if intent["error"] == "native_identity_changed":
                intent["wrong_ref"] = True
            if isinstance(exc, CadError):
                intent.update(message=str(exc), details=exc.details,
                              preflight_refused=exc.details.get("phase") == "before_write"
                              and exc.details.get("write_status") == "not_applied")
            flow.journal.save(state, "edit_writer_error", {"key": intent["key"], "error": intent["error"]})
        return _readback(flow, state, policy)
    finally:
        if fence is not None:
            flow.control.finish(fence, uncertain=bool(state.get("edit_intent")))


def edit_document(flow, document_id, object_ref, operation, parameters, expected_revision, idempotency_key):
    from .workflow import nonempty

    flow._require_writer()
    flow._available()
    key = nonempty(idempotency_key, "idempotency_key")
    ref = nonempty(object_ref, "object_ref")
    kind = nonempty(operation, "operation")
    nonempty(expected_revision, "expected_revision")
    if not isinstance(parameters, dict) or not parameters or not all(isinstance(name, str) for name in parameters):
        raise CadError("invalid_argument", "parameters должен содержать непустой набор полей правки.")
    try:
        request = digest([ref, kind, parameters, expected_revision])
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise CadError("invalid_argument", "Поля правки должны содержать конечные значения JSON.") from exc

    with flow.journal.gate():
        state = flow.journal.load(document_id)
        if state["descriptor"]["mode"] != flow.backend.mode:
            raise CadError("wrong_backend", "Документ зарегистрирован для другого исполнителя.")
        if key in state.get("reserved_edit_keys", ()) or key in state["runs"] or key in state.get("reserved_run_keys", ()):
            raise CadError("idempotency_conflict", "Ключ уже принадлежит другому запросу.")
        previous = state.get("edit_runs", {}).get(key)
        if previous and previous["request"] != request:
            raise CadError("idempotency_conflict", "Ключ правки уже связан с другим запросом.")
        flow._expire(state)
        if state.get("step"):
            raise CadError("window_busy", "Сначала завершите текущий шаг интерфейса.")
        flow._window_free(state)
        if state.get("intent") or unresolved(state):
            raise CadError("recovery_required", "Сначала сверьте незавершённое построение.")
        pending = state.get("edit_intent")
        if pending and pending["key"] != key:
            require_no_edit(state)
        policy = flow._current_policy(state)
        if "api" not in policy["readers"]:
            raise CadError("unsupported_edit", "Правка требует разрешённого чтения через API.")
        if pending:
            return _readback(flow, state, policy)
        if previous:
            snap = flow._read(state, policy)
            flow._refresh(state, snap)
            result = previous["result"]
            if state["revision"] == result["revision"]:
                return {**result, "replayed": True}
            obj = snap["objects"].get(ref, {})
            return {**result, "status": "stale", "edit_revision": result["revision"], "replayed": True,
                    "revision": state["revision"], "plan_id": state["latest_plan"],
                    "properties": obj.get("properties")}
        if "api" not in policy["writers"]:
            raise CadError("unsupported_edit", "Правка требует разрешённой записи через API.")
        capability = flow._capabilities().get(kind, {})
        entry = tool_registry.edit_entry(kind)
        if (capability.get("edit") is not True or "api" not in capability.get("writers", ())
                or capability.get("status") in ("unsupported", "unavailable", "disabled")
                or not entry or not callable(getattr(entry[0], "update", None))
                or not callable(getattr(flow.backend, "edit_checked", None))):
            raise CadError("unsupported_edit", "Этот исполнитель не объявляет нативную правку операции.",
                           {"operation": kind})
        snap = flow._read(state, policy)
        flow._refresh(state, snap)
        if expected_revision != state["revision"]:
            raise CadError("stale_revision", "Редакция документа изменилась. Нужен свежий осмотр.",
                           {"revision": state["revision"]})
        intent = _prepare(state, ref, kind, parameters, capability, entry)
        intent.update(key=key, request=request, patch=parameters,
                      no_op=_observe(state, intent, snap, policy)["status"] == "verified")
        return _dispatch(flow, state, intent, policy)
