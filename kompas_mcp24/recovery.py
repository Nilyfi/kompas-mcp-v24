"""Recover only the saved working file. The prior process's write remains in its journal."""

from .common import CadError, digest
from .edit_workflow import reserved_edit_keys
from .workflow import file_hash
from .workflow_observations import document_policy, measure, policy_of, rebind, refresh


def pending_writes(flow, state):
    pending = {}
    for logical, record in state["known"].items():
        if record.get("recovery_absence"):
            pending[logical] = (record["op"], record.get("before"), record["recovery_origin"])
            continue
        if record["status"] not in ("unknown", "ambiguous", "stale_revision"):
            continue
        origin = record.get("recovery_origin")
        if not origin and record.get("run"):
            origin = {"document_id": state["id"], "key": record["run"]}
        if origin:
            pending[logical] = (record["op"], record.get("before"), origin)
    intent = state.get("intent")
    if intent:
        op, _ = flow._step_op(state, intent)
        pending[op["id"]] = (op, intent["before"], {"document_id": state["id"], "key": intent["key"]})
    return pending


def object_refs(value):
    if isinstance(value, list):
        for item in value:
            yield from object_refs(item)
    elif isinstance(value, str):
        yield value


def added_on_disk(before, saved):
    """Return new refs only if the entire prior drawing can be uniquely identified in the copy."""
    if (not before or before.get("scope_complete") is not True or not saved["complete"] or saved.get("modified") is not False
            or any(before.get(k) != saved.get(k) for k in ("views", "sheets", "active_view"))):
        return None
    inventory = {}
    for ref, obj in before["objects"].items():
        props = obj["properties"]
        parents = [parent for key in ("target", "outer", "islands") for parent in object_refs(props.get(key))]
        inventory[ref] = {"ref": ref, "object": obj, "status": "verified", "op": {"depends_on": parents}}
    correspondence = rebind(inventory, saved)
    if any(not item.get("ref") for item in correspondence.values()):
        return None
    return saved["objects"].keys() - {item["ref"] for item in correspondence.values()}


def possible_matches(branch, snap, op):
    candidates = {}
    parents_known = all(branch["known"].get(name, {}).get("status") == "verified" for name in op["depends_on"])
    for ref, obj in snap["objects"].items():
        if obj["view"] == op["view"] and obj["properties"].get("native_type") == op["op"]:
            reading = measure(branch, op, ref, snap, branch["policy"]) if parents_known else None
            if reading is None or reading["status"] not in ("mismatch", "conflict"):
                candidates[ref] = reading
    return candidates, parents_known


def classify_copy(branch, saved, op, before, *, only_pending, allow_match):
    """A matching object describes this new revision, never authorship in the lost session."""
    candidates, parents_known = possible_matches(branch, saved, op)
    added = added_on_disk(before, saved)
    if only_pending and parents_known and added is not None:
        if not added and not candidates:
            return "absent", [], None
        if allow_match and len(added) == 1 and added == candidates.keys():
            ref = next(iter(added))
            if (candidates[ref]["status"] == "verified"
                    and all(row.get("ref") != ref for row in branch["known"].values())):
                return "matched", [ref], candidates[ref]
    refs = sorted(candidates.keys() | (added or set()))
    return ("ambiguous" if len(refs) > 1 else "unresolved"), refs, None


def refresh_absences(branch, snap):
    """A manual addition after recovery invalidates the old permission to create on this branch."""
    changed = False
    for record in branch["known"].values():
        if not record.get("recovery_absence") or record.get("checked_revision") == branch["revision"]:
            continue
        candidates, parents_known = possible_matches(branch, snap, record["op"])
        before = record["before"]
        same_context = all(before.get(k) == snap.get(k) for k in ("views", "sheets", "active_view"))
        status = "ambiguous" if len(candidates) > 1 else "unknown"
        if snap["complete"] and parents_known and same_context and not candidates:
            status = "absent_in_copy"
        record.update(status=status, candidates=sorted(candidates), checked_revision=branch["revision"])
        changed = True
    return changed


def reserved_keys(state):
    return sorted(set(state.get("runs", {})) | set(state.get("reserved_run_keys", ())))


def restore_lineage(state, previous, snap):
    """A registered branch or checkpoint opened under a new ID retains its duplicate guards."""
    state["reserved_run_keys"] = reserved_keys(previous)
    refresh_absences(state, snap)
    for record in state["known"].values():
        if record.get("recovery_origin") and not record.get("recovery_absence"):
            candidates, _ = possible_matches(state, snap, record["op"])
            added = added_on_disk(record.get("before"), snap)
            refs = sorted(candidates.keys() | (added or set()))
            record.update(status="ambiguous" if len(refs) > 1 else "unknown", ref=None, candidates=refs)


def new_branch(flow, source, branch_id, policy, pending):
    from .native import recovery_source

    previous = source["descriptor"]
    location = recovery_source(flow.backend.workspace, previous)
    checksum = file_hash(location)
    descriptor = flow.backend.open_recovery_copy(previous, checksum)
    copy_path = flow._location(descriptor["path"])
    if descriptor["instance"] == previous["instance"] or copy_path.samefile(location):
        raise CadError("stale_document", "Для восстановления требуется отдельная рабочая копия.")
    plans = {digest([branch_id, spec]): spec for spec in source["plans"].values()}
    latest = source["plans"].get(source["latest_plan"])
    branch = {"id": branch_id, "address": flow._address(copy_path), "descriptor": descriptor, "policy": policy,
              "plans": plans, "latest_plan": digest([branch_id, latest]) if latest else None, "known": {},
              "runs": {}, "reserved_run_keys": reserved_keys(source),
              "intent": None, "step": None, "sequence": 0, "revision": None}
    if edit_keys := reserved_edit_keys(source):
        branch["reserved_edit_keys"] = edit_keys
    saved = flow._read(branch, policy)
    if file_hash(copy_path) != checksum or file_hash(location) != checksum:
        raise CadError("unstable_file", "Исходный файл или его отдельная копия изменились во время чтения.",
                       {"source_path": str(location), "working_copy": str(copy_path)})
    refresh(branch, saved)
    branch["known"] = rebind({k: v for k, v in source["known"].items() if k not in pending}, saved)
    flow._inspect_objects(branch, saved, policy)
    operations = {}
    for logical, (op, before, origin) in pending.items():
        status, refs, verification = classify_copy(branch, saved, op, before, only_pending=len(pending) == 1,
                                                  allow_match=not origin.get("absent_copy"))
        operations[logical] = {**origin, "previous_write_status": "unknown", "saved_state": status, "candidates": refs}
        if status == "matched":
            ref, = refs
            branch["known"][logical] = {"op": op, "ref": ref, "object": saved["objects"][ref],
                                        "status": "verified", "verification": verification, "ui_evidence": []}
        else:
            # The old run may only be reconciled in its own live instance.
            binding_status = {"absent": "absent_in_copy", "ambiguous": "ambiguous", "unresolved": "unknown"}[status]
            if status == "absent":
                origin = {**origin, "absent_copy": branch_id}
            branch["known"][logical] = {"op": op, "ref": None, "status": binding_status, "candidates": refs,
                                        "before": before, "recovery_origin": origin, "checked_revision": branch["revision"],
                                        "recovery_absence": bool(origin.get("absent_copy"))}
    branch["recovery"] = {"source_document_id": source["id"], "source_path": str(location), "source_sha256": checksum,
                          "source_instance": previous["instance"], "previous_memory": "unobserved",
                          "copy_revision": branch["revision"], "copy_unmodified_at_read": saved.get("modified") is False,
                          "operations": operations}
    if edit := source.get("edit_intent"):
        before = edit["before"]["objects"][edit["ref"]]
        candidates = sorted(ref for ref, row in saved["objects"].items() if row == before)
        branch["recovery"]["edit"] = {
            "previous_object_ref": edit["ref"], "operation": edit["op"]["op"],
            "previous_write_status": "unknown", "saved_state": "unresolved", "prior_value_candidates": candidates,
        }
    flow.journal.save(branch, "recovered_saved_copy", branch["recovery"])
    return {**flow._document_result(branch), "recovery": branch["recovery"]}


def recover_document(flow, document_id, path, metadata):
    flow._require_writer()
    if not isinstance(document_id, str) or not document_id:
        raise CadError("invalid_argument", "Для восстановления укажите зарегистрированный document_id.")
    if not isinstance(metadata, dict) or set(metadata) - {"policy", "ui_only"}:
        raise CadError("invalid_argument", "Для восстановления можно задать только ограничения каналов.")
    with flow.journal.gate():
        source = flow.journal.load(document_id)
        if source["descriptor"]["mode"] != "kompas" or flow.backend.mode != "kompas":
            raise CadError("wrong_backend", "Для восстановления CDW нужен нативный исполнитель испытания.")
        if path is not None and flow._address(path) != source["address"]:
            raise CadError("invalid_argument", "Восстановление читает рабочий путь зарегистрированного документа.")
        for other in flow.journal.active_steps("kompas"):
            if not flow._expire(other):
                raise CadError("window_busy", "Сначала завершите ожидающий шаг интерфейса.")
        source = flow.journal.load(document_id)  # an expired UI intent now belongs to the journal
        policy = document_policy(metadata, flow._current_policy(source))
        while True:
            address = source["address"]
            if flow._address(source["descriptor"]["path"]) != address:
                raise CadError("stale_document", "Рабочий путь документа изменился.")
            flow.journal.guard_other_journals("kompas", address=address, edit_document=source["id"])
            flow.journal.guard_reopen(address, recovering=source["id"])
            pending = pending_writes(flow, source)
            if not pending and not source.get("edit_intent") and not source.get("recovery"):
                raise CadError("recovery_not_required", "В журнале нет незавершённой записи для восстановления.")
            policy = policy_of(flow._current_policy(source), policy)
            for _, _, origin in pending.values():
                run = source["runs"].get(origin["key"])
                if run:
                    policy = policy_of(source["plans"][run["plan_id"]]["policy"], policy)
            checkpoint = flow._checkpoint_record(source["descriptor"]["path"], address)
            if checkpoint:
                policy = policy_of(flow._current_policy(checkpoint), policy)
            if "api" not in policy["readers"]:
                raise CadError("ui_unavailable", "Для восстановления недоступно чтение CDW через разрешённый канал.")
            # The same request after a lost reply selects the same working branch.
            branch_id = digest(["native-saved-recovery/1", source["id"]])
            existing = flow.journal.find(branch_id)
            if not existing:
                return new_branch(flow, source, branch_id, policy, pending)
            policy = policy_of(flow._current_policy(existing), policy)
            try:
                current = flow._read(existing, policy)
            except CadError as exc:
                if exc.code != "stale_document":
                    raise
                source = existing  # another restart: recover the latest branch's saved bytes
                continue
            existing["policy"] = policy
            flow._refresh(existing, current)
            flow.journal.save(existing, "recovery_copy_selected")
            return {**flow._document_result(existing), "recovery": existing["recovery"]}
