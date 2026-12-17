"""Local CAD workflow with durable write intent and independent post-action reads."""

import copy
import hashlib
import json
import os
import secrets
import tempfile
import time
import uuid
from pathlib import Path

from .common import CadError, digest, inside
from .journal import Journal, window_key
from .navigator import CARDS
from .planning import compile_plan, plan_sheet
from .evidence import evaluate
from .workflow_observations import (
    annotation_summary, can_read_missing_with_ui, check_annotations, compare_scope, context_changed, document_policy, measure, normalize_region,
    views_observed, watched_views,
    pending_relations, policy_of, read_snapshot, rebind, refresh, report_relations, scope,
    ui_observations,
)


def outcome(op, write, status, **details):
    return {"id": op["id"], "write_status": write, "status": status, **details}


def file_hash(path):
    with path.open("rb") as data:
        return hashlib.file_digest(data, "sha256").hexdigest()


def nonempty(value, label):
    if not isinstance(value, str) or not value.strip():
        raise CadError("invalid_argument", f"Укажите непустое строковое поле {label}.")
    return value


class Workflow:
    def __init__(self, state_dir: Path, backend, *, coordination=None):
        self.backend = backend
        workspace = getattr(backend, "workspace", None)
        common = inside(Path(workspace), ".kompas-mcp24") if workspace and backend.mode != "inspect" else None
        self.journal = Journal(state_dir, coordination if coordination is not None else common)
        self.control = None
        if backend.mode == "shared":
            from .collaboration import SharedControl
            self.control = SharedControl(state_dir)

    def _available(self):
        if self.control is not None:
            self.control.check()

    def _require_writer(self):
        if self.backend.mode == "inspect":
            raise CadError("read_only", "Этот экземпляр разрешает только чтение выбранного снимка.")

    def _capabilities(self):
        caps = self.backend.capabilities()
        if self.backend.mode == "inspect":
            caps = copy.deepcopy(caps)
            for row in caps.values():
                row["writers"] = []
                for variant in row.get("variants", {}).values():
                    variant["writers"] = []
        return caps

    def _location(self, path):
        workspace = getattr(self.backend, "workspace", None)
        if workspace:
            return inside(Path(workspace), path)
        return Path(path).expanduser().resolve()

    def _address(self, path):
        return self.backend.mode + "|" + os.path.normcase(str(self._location(path)))

    def _read(self, state, policy):
        if state["descriptor"]["mode"] != self.backend.mode:
            raise CadError("wrong_backend", "Документ был зарегистрирован для другого исполнителя.")
        try:
            return read_snapshot(self.backend, state["descriptor"], policy_of(policy, state["policy"]))
        except CadError as exc:
            if (self.control is not None and state["descriptor"].get("shared_document")
                    and exc.code in ("stale_document", "ownership_changed")):
                self.control.end_session(state["descriptor"]["path"], state["id"])
            raise

    def _refresh(self, state, snap):
        changed = refresh(state, snap)
        if changed and self.control is not None:
            self.control.invalidate(state["descriptor"]["path"], revision=state["revision"])
        if any(record.get("recovery_absence") for record in state["known"].values()):
            from .recovery import refresh_absences
            changed = refresh_absences(state, snap) or changed
        if changed:
            self.journal.save(state, "observed_revision", {"revision": state["revision"],
                                                         "complete": snap.get("complete", False)})

    def _expire(self, state):
        pending = state.get("step")
        if not pending or pending["expires_at"] > time.time():
            return False
        self._abandon(state, pending, "token_expired")
        return True

    def _abandon(self, state, step, reason):
        op, run = self._step_op(state, step)
        record = state["known"].get(op["id"], {"op": op})
        if step["action"] == "create":
            result = outcome(op, "unknown", "unknown", reason=reason)
            record.update(status="unknown", before=step["before"], run=step["key"])
        else:
            result = outcome(op, "applied", "partial", reason=reason, ref=record.get("ref"),
                             verification=record.get("verification", {}))
            record.update(status="partial")
        state["known"][op["id"]] = record
        run["results"][op["id"]] = result
        state["step"] = None
        run["last_revision"] = state["revision"]
        self.journal.save(state, reason, {"id": op["id"], "write_status": result["write_status"]})
        self._release_window(step, uncertain=step["action"] == "create")

    def _release_window(self, step, *, uncertain=False):
        if self.control is not None and step.get("control_fence"):
            self.control.finish(step["control_fence"], uncertain=uncertain)

    def _window_free(self, state):
        window = window_key(state["descriptor"])
        self.journal.guard_other_journals(self.backend.mode, window, state["address"], edit_document=state["id"])
        for other in self.journal.other_pending(window, state["id"]):
            if not self._expire(other):
                raise CadError("window_busy", "В этом экземпляре CAD ожидается завершение другого шага.")

    def document(self, action, path=None, document_id=None, metadata=None):
        self._available()
        if action == "recover":
            from .recovery import recover_document
            return recover_document(self, document_id, path, metadata or {})
        if action == "create":
            self._require_writer()
        metadata = dict(metadata or {})
        if action == "attach":
            if self.backend.mode != "shared" or not path:
                raise CadError("invalid_action", "Для attach нужен совместный режим и путь открытого CDW.")
            action = "open"
            metadata["shared_document"] = True
        elif "shared_document" in metadata:
            raise CadError("invalid_argument", "Для совместной правки открытого файла используйте attach.")
        with self.journal.gate():
            if action in ("status", "inspect") or (action == "select" and document_id and not path):
                state = self.journal.load(document_id)
                if "policy" in metadata or "ui_only" in metadata:
                    state["policy"] = document_policy(metadata, state["policy"])
                    self.journal.save(state, "document_policy_updated")
                self._expire(state)
                policy = self._current_policy(state)
                snap = self._read(state, policy)
                if state.get("edit_intent") and snap["_channel"] == "api":
                    from .edit_workflow import reconcile_edit
                    reconcile_edit(self, state, snap, policy)
                else:
                    self._refresh(state, snap)
                return self._document_result(state)
            if action not in ("create", "open", "select", "reopen"):
                raise CadError("invalid_action", "Допустимы open, create, select, status и reopen.")
            previous = self.journal.load(document_id) if document_id else None
            if previous and not path:
                path = previous["descriptor"]["path"]
            if action != "create" and not path:
                raise CadError("invalid_argument", "Для открытия нужен путь документа.")
            address = self._address(path) if path else None
            previous = previous or (self.journal.at_address(address) if address else None)
            if address:
                self.journal.guard_reopen(address)
            saved = self._checkpoint_record(path, address) if address and action != "create" else None
            upper = self._current_policy(previous) if previous else None
            if saved:
                upper = policy_of(self._current_policy(saved), upper)
            policy = document_policy(metadata, upper)
            if self.backend.mode == "inspect":
                policy["writers"] = []
            api_open = "api" in policy["readers"] and (action != "create" or "api" in policy["writers"])
            opener = self.backend.open_document if api_open else getattr(self.backend, "open_document_ui", None)
            if not callable(opener):
                raise CadError("ui_unavailable", "Открытие документа через разрешённый канал недоступно.")
            # Opening another drawing can steal focus from an outstanding UI command.
            self.journal.guard_other_journals(self.backend.mode, address=address)
            for other in self.journal.active_steps(self.backend.mode):
                if not self._expire(other):
                    raise CadError("window_busy", "У экземпляра CAD есть незавершённый шаг через окно.")
            descriptor = opener(path, action == "create", metadata)
            address = self._address(descriptor["path"])
            same = (previous and previous["address"] == address and
                    all(previous["descriptor"].get(k) == descriptor.get(k)
                        for k in ("instance", "document_uid", "mode")))
            if same:
                state = previous
                state["policy"] = policy
                state["descriptor"] = descriptor
                self._refresh(state, self._read(state, policy))
                self.journal.save(state, "selected")
                return self._document_result(state)
            state = {"id": uuid.uuid4().hex, "address": address, "descriptor": descriptor,
                     "policy": policy, "plans": {}, "latest_plan": None, "known": {},
                     "runs": {}, "intent": None, "step": None, "sequence": 0, "revision": None}
            snap = self._read(state, policy)
            refresh(state, snap)
            restored = saved
            registered_branch = (action in ("open", "select") and previous and previous.get("reserved_run_keys") and path
                                 and self._address(path) == previous["address"])
            if not restored and previous and (action == "reopen" or registered_branch):
                restored = previous
            if restored:
                state["known"] = rebind(restored["known"], snap)
                # Plan IDs are bound to a document; the checkpoint gets new IDs.
                ids = {}
                for old_id, spec in restored["plans"].items():
                    new_id = digest([state["id"], spec])
                    state["plans"][new_id] = spec
                    ids[old_id] = new_id
                state["latest_plan"] = ids.get(restored.get("latest_plan"))
                self._inspect_objects(state, snap, self._current_policy(state))
                if restored.get("reserved_run_keys"):
                    from .recovery import restore_lineage
                    restore_lineage(state, restored, snap)
            from .edit_workflow import reserved_edit_keys
            edit_keys = set(reserved_edit_keys(previous or {})) | set(reserved_edit_keys(restored or {}))
            if edit_keys:
                state["reserved_edit_keys"] = sorted(edit_keys)
            self.journal.save(state, "opened", {"revision": state["revision"],
                                               "checkpoint_sha256": saved["sha256"] if saved else None})
            return self._document_result(state)

    def _checkpoint_record(self, path, address):
        saved = self.journal.checkpoint_at(address)
        location = self._location(path)
        manifest = location.with_name(location.name + ".manifest.json")
        if not saved and manifest.is_file():
            try:
                data = self._location(manifest).read_bytes()
                metadata = json.loads(data)
                if not isinstance(metadata, dict) or metadata.get("format") != "kompas-mcp24-checkpoint/1":
                    raise ValueError("format")
                checksum = metadata["sha256"]
                trusted = self.journal.checkpoint_by_manifest(hashlib.sha256(data).hexdigest())
                if trusted and trusted["sha256"] != checksum:
                    raise ValueError("hash")
                # An unregistered companion can restrict access; it cannot restore
                # bindings or independently permit a COM call on behalf of an old plan.
                upper = trusted["policy"] if trusted else policy_of({"ui_only": True})
                saved = {"sha256": checksum, "known": {}, "plans": {}, "latest_plan": None,
                         "policy": policy_of(metadata.get("policy"), upper)}
                if trusted and trusted.get("reserved_edit_keys"):
                    saved["reserved_edit_keys"] = trusted["reserved_edit_keys"]
            except (KeyError, OSError, ValueError) as exc:
                raise CadError("checkpoint_manifest_invalid", "Не удалось подтвердить манифест контрольной копии.") from exc
        if saved and file_hash(location) != saved["sha256"]:
            raise CadError("checkpoint_changed", "Файл контрольной копии изменён после сохранения.")
        return saved

    @staticmethod
    def _current_policy(state):
        current = state["plans"].get(state.get("latest_plan"))
        return policy_of(current["policy"] if current else None, state["policy"])

    def _document_result(self, state):
        from .native_layout import blank_sheet_definition
        access = {}
        if self.control is not None and state["descriptor"].get("shared_document") and not state["descriptor"].get("read_only"):
            access["edit_access"] = self.control.offer_edit_target(state["descriptor"]["path"], state["id"])
        return {**state["descriptor"], **access, **blank_sheet_definition(state["snapshot"]),
                "document_id": state["id"], "revision": state["revision"],
                "sheets":state["snapshot"].get("sheets", state["descriptor"].get("sheets")),
                "plan_id": state["latest_plan"], "status": "open", "policy": state["policy"],
                "capabilities": self._capabilities(),
                "scope_complete": state["snapshot"].get("complete") is True,
                "inventory_complete": state["snapshot"].get("inventory_complete") is True,
                "warnings": state["snapshot"].get("warnings", []),
                "bindings": {name: {"ref": rec.get("ref"), "status": rec["status"],
                                    "candidates": rec.get("candidates", [])}
                             for name, rec in state["known"].items()}}

    def plan(self, document_id, payload, policy=None, *, summary=False):
        from .edit_workflow import require_no_edit

        self._available()
        with self.journal.gate():
            state = self.journal.load(document_id)
            require_no_edit(state)
            if state["descriptor"]["mode"] != self.backend.mode:
                raise CadError("wrong_backend", "Для плана нужен документ этого исполнителя.")
            routes = policy_of(policy, state["policy"])
            if self.control is not None:
                self._refresh(state, self._read(state, routes))
            views = state["snapshot"].get("views", state["descriptor"]["views"])
            sheets = state["snapshot"].get("sheets", state["descriptor"].get("sheets"))
            result = compile_plan(payload, {**state["descriptor"], "views": views, "sheets":sheets},
                                  self._capabilities(), routes)
            return self._store_plan(state, result, routes, summary=summary)

    def _store_plan(self, state, result, routes, *, summary=False):
        """Caller holds the journal gate from snapshot through compilation and storage."""
        document_id = state["id"]
        if self.control is not None:
            self.control.publish(document=state["descriptor"]["path"], operation="Планирование",
                                 state="Сохранение плана", owner=document_id)
        views = state["snapshot"].get("views", state["descriptor"]["views"])
        spec = {"plan": result, "policy": routes, "document_views": views}
        plan_id = digest([document_id, spec])
        state["plans"][plan_id] = spec
        state["latest_plan"] = plan_id
        self.journal.save(state, "planned", {"plan_id": plan_id, "status": result["status"]})
        if summary:
            result = {"status": result["status"], "issues": result["issues"],
                      "operation_count": len(result["operations"]), "sheet": result.get("sheet")}
        return {**result, "document_id": document_id, "plan_id": plan_id, "revision": state["revision"]}

    @staticmethod
    def _plan(state, plan_id):
        if plan_id not in state["plans"]:
            raise CadError("unknown_plan", "План не принадлежит выбранному документу.")
        return state["plans"][plan_id]

    @staticmethod
    def _selected(state, run):
        plan = state["plans"][run["plan_id"]]["plan"]
        return [op for op in plan["operations"] if op["group"] == run["group"]]

    def _step_op(self, state, step):
        run = state["runs"][step["key"]]
        return next(op for op in self._selected(state, run) if op["id"] == step["logical"]), run

    def _response(self, state, key):
        run = state["runs"][key]
        selected = self._selected(state, run)
        operations = [run["results"][op["id"]] for op in selected if op["id"] in run["results"]]
        spec = state["plans"][run["plan_id"]]
        facts = self._known_for_plan(state, spec["plan"], state["snapshot"],
                                     policy_of(spec["policy"], state["policy"]))
        for i, item in enumerate(operations):
            fact = facts.get(item["id"], {})
            if item["status"] == "verified" and fact.get("status") != "verified":
                operations[i] = {**item, "status": "stale", "verification": fact.get("verification", {"status": "partial"})}
        names = {op["id"] for op in selected}
        checked = report_relations(state, spec["plan"], facts)
        relations = {r["id"]: checked[r["id"]] for r in spec["plan"]["relations"]
                     if names.intersection(m["target"] for m in r["measurements"])}
        result = {"document_id": state["id"], "plan_id": run["plan_id"], "revision": state["revision"],
                  "group": run["group"], "operations": operations, "relations": relations, "mode": self.backend.mode}
        step = state.get("step")
        if step and step["key"] == key:
            if self.control is not None:
                self.control.check(step["control_fence"])
            return {**result, "status": "ui_required", "token": step["token"],
                    "step": {k: v for k, v in step.items() if k not in ("before", "key", "logical", "control_fence")}}
        statuses = {x["status"] for x in operations}
        if statuses == {"verified"}:
            statuses.update(r["status"] for r in relations.values())
        return {**result, "status": statuses.pop() if len(statuses) == 1 else "partial"}

    def _ask_ui(self, state, key, op, action, before, bindings, turn=None):
        self._window_free(state)
        run = state["runs"][key]
        fence = None
        if turn is not None:
            if state["descriptor"].get("visible") is False:
                raise CadError("ui_target_hidden", "Для шага через окно сохраните контрольную копию, "
                               "откройте её в КОМПАСе и подключите через attach.",
                               {"operation":op["id"], "action":action, "revision":state["revision"]})
            # Keep a post-write inspection resumable even if no UI token has been issued yet.
            run["window_request"] = {"logical": op["id"], "action": action, "bindings": bindings}
            self.journal.save(state, "window_requested", {"operation": op["id"], "revision": state["revision"]})
            fence = turn.acquire_window(op, action, self.backend.prepare_ui)
            try:
                self.backend.prepare_ui(state["descriptor"])
                self.control.check(fence)
            except BaseException:
                self.control.finish(fence)
                raise
        native_view = before.get("views", state["descriptor"]["views"]).get(op["view"], {}).get("native_view")
        if native_view is not None and "active_view" in before and before["active_view"] != native_view:
            if fence:
                self.control.finish(fence)
            raise CadError("view_not_active", "Выберите предусмотренный планом вид и заново проверьте редакцию.",
                           {"view": op["view"], "active_view": before["active_view"]})
        token = secrets.token_urlsafe(32)
        card = next((entry for entry in CARDS if entry["operation"] == op["op"]), {})
        step = {"token": token, "key": key, "logical": op["id"], "document_id": state["id"],
                "instance": state["descriptor"]["instance"], "view": op["view"], "operation": op["id"],
                "command": op["op"], "action": action, "params": op["params"], "required": op["required"],
                "readers": op["readers"], "revision": state["revision"], "before": before,
                "object_ref": state["known"].get(op["id"], {}).get("ref"), "expires_at": time.time() + 300,
                "bindings": {dep: bindings[dep] for dep in op["depends_on"] if dep in bindings},
                "instruction": card.get("command", op["op"]) if action == "create" else
                               "Повторно выберите созданный объект и прочитайте его параметры.",
                "check": card.get("verify"), "receipt_phase": "post_selection"}
        state["step"] = step
        if fence:
            step["control_fence"] = fence
            run.pop("window_request", None)
        run["results"][op["id"]] = outcome(op, "applied" if action == "inspect" else "unknown", "ui_required")
        run["last_revision"] = state["revision"]
        self.journal.save(state, "ui_step", {"id": op["id"], "action": action, "revision": state["revision"]},
                          ticket_hash=digest(token))

    @staticmethod
    def _require_revision(state, expected, *, archiving=False, views=None):
        if expected != state["revision"]:
            raise CadError("stale_revision", "Редакция документа изменилась. Нужен свежий осмотр.",
                           {"revision": state["revision"]})
        observed = state["snapshot"].get("inventory_complete") is True if archiving else views_observed(state["snapshot"], views)
        if not observed:
            raise CadError("scope_unobservable", "Состав объектов и соседних границ прочитан не полностью.",
                           {"warnings": state["snapshot"].get("warnings", [])})

    def edit(self, document_id, object_ref, operation, parameters, expected_revision, idempotency_key):
        from .edit_workflow import edit_document

        return edit_document(self, document_id, object_ref, operation, parameters, expected_revision, idempotency_key)

    def apply(self, document_id, plan_id, expected_revision, idempotency_key, group="default", *, batch=False):
        from . import batch_workflow
        from .edit_workflow import require_no_edit, reserved_edit_keys

        self._require_writer()
        self._available()
        key = nonempty(idempotency_key, "idempotency_key")
        with self.journal.gate():
            state = self.journal.load(document_id)
            if key in state.get("reserved_run_keys", ()) or key in reserved_edit_keys(state):
                raise CadError("idempotency_conflict", "Ключ принадлежит запросу прежнего документа.")
            require_no_edit(state)
            spec = self._plan(state, plan_id)
            self._expire(state)
            run = state["runs"].get(key)
            if run and (plan_id != run["plan_id"] or group != run["group"] or batch != run.get("batch", False) or
                        expected_revision != run["initial_revision"]):
                raise CadError("idempotency_conflict", "Ключ повтора уже связан с другим запросом.")
            if batch:
                batch_workflow.validate(self, state, spec, group)
            if state.get("step"):
                if state["step"]["key"] != key:
                    raise CadError("window_busy", "Сначала завершите выданный шаг интерфейса.")
                return self._pending_replay(state, key, spec)
            self._window_free(state)
            intent = state.get("intent")
            if batch and not run and not intent:
                # The native batch re-reads this entire baseline in its STA immediately before Add.
                snap = state["snapshot"]
            else:
                snap = self._read(state, spec["policy"])
                if intent:
                    self._reconcile(state, intent, snap)
                    if intent.get("batch") and state.get("intent"):
                        if intent["key"] == key:
                            return batch_workflow.response(state, key)
                        raise CadError("recovery_required", "Сначала завершите чтение ранее записанной группы.")
                else:
                    self._refresh(state, snap)
            views = snap.get("views", state["descriptor"]["views"])
            layout = {"mode":self.backend.mode, "sheets":snap.get("sheets", state["descriptor"].get("sheets"))}
            plan_sheet(layout, spec["plan"].get("sheet"))
            monitored = watched_views(spec["plan"], [op for op in spec["plan"]["operations"] if op["group"] == group])
            if any(views.get(op["view"]) != spec["document_views"].get(op["view"])
                   for op in spec["plan"]["operations"] if op["group"] == group):
                raise CadError("stale_plan", "Привязка вида изменилась со времени подготовки плана.",
                               {"revision": state["revision"]})
            if run:
                self._require_revision(state, run["last_revision"], views=monitored)
            else:
                self._require_revision(state, expected_revision, views=monitored)
                run = {"plan_id": plan_id, "group": group, "initial_revision": expected_revision,
                       "last_revision": expected_revision, "results": {}}
                if not self._selected(state, run):
                    raise CadError("unknown_group", "Такой группы операций в плане нет.")
                if batch:
                    batch_workflow.require_new(self, state, run)
                    run["batch"] = True
                state["runs"][key] = run
                self.journal.save(state, "group_started", {"key": key, "plan_id": plan_id, "group": group,
                                                          "revision": expected_revision})
            if batch:
                return batch_workflow.apply(self, state, key, snap)
            return self._advance(state, key, retry=True)

    def _pending_replay(self, state, key, spec):
        step = state["step"]
        if self.control is not None:
            self.control.check(step["control_fence"])
            self.backend.prepare_ui(state["descriptor"])
        now = self._read(state, spec["policy"])
        before = step["before"]
        self._refresh(state, now)
        op, _ = self._step_op(state, step)
        monitored = watched_views(spec["plan"], [op])
        ignore = step.get("object_ref") if step["action"] == "inspect" else None
        if views_observed(now, monitored, except_target=ignore) and digest(scope(now)) == digest(scope(before)):
            return self._response(state, key)
        delta = compare_scope(before, now)
        if (step["action"] == "create" and views_observed(before, monitored) and
                not context_changed(before, now) and not delta["removed"] and not delta["changed"] and
                len(delta["added"]) == 1 and views_observed(now, monitored, except_target=delta["added"][0]) and
                now["objects"][delta["added"][0]]["view"] == step["view"]):
            result = self._response(state, key)
            result["step"].update(action="report", object_ref=delta["added"][0],
                                  instruction="Выберите уже появившийся объект и верните показания.")
            return result
        self._abandon(state, step, "stale_revision")
        raise CadError("stale_revision", "Участок ожидающего шага изменился. Требуется осмотр.",
                       {"revision": state["revision"], "delta": delta})

    @staticmethod
    def _may_create(record, op):
        if not record or record["status"] == "not_applied":
            return True
        return record["status"] == "absent_in_copy" and all(
            record["op"].get(k) == op.get(k) for k in ("op", "view", "params", "expected"))

    def _advance(self, state, key, *, retry):
        if self.control is None:
            return self._advance_group(state, key, retry=retry)
        from .shared_workflow import DrawingTurn
        with DrawingTurn(self.control, state, key) as turn:
            return self._advance_group(state, key, retry=retry, turn=turn)

    def _advance_group(self, state, key, *, retry, turn=None):
        run = state["runs"][key]
        spec = self._plan(state, run["plan_id"])
        policy = policy_of(spec["policy"], state["policy"])
        monitored = watched_views(spec["plan"], self._selected(state, run))
        if turn is not None and run.get("window_request"):
            waiting = run["window_request"]
            op = next(o for o in self._selected(state, run) if o["id"] == waiting["logical"])
            self._ask_ui(state, key, op, waiting["action"], state["snapshot"], waiting["bindings"], turn)
            return self._response(state, key)
        for op in self._selected(state, run):
            result = run["results"].get(op["id"])
            if result:
                # A resumed panel can release an unstarted dependent in the same group.
                # A failed writer still requires an explicit retry from the caller.
                reconsider = result["status"] == "blocked_dependency" or (
                    retry and result["status"] in ("not_applied", "blocked_revision"))
                if result["write_status"] != "not_applied" or not reconsider:
                    continue
            self._available()
            current = self._read(state, policy)
            self._refresh(state, current)
            self._require_revision(state, run["last_revision"], views=monitored)
            status = op.get("status", "ready")
            facts = self._known_for_plan(state, spec["plan"], current, policy)
            effective = {name: fact["ref"] for name, fact in facts.items() if fact["status"] == "verified"}
            relations = report_relations(state, spec["plan"], facts)
            pending = pending_relations(op, spec["plan"], relations)
            if status != "ready" or not op.get("writer"):
                result = outcome(op, "not_applied", status if status != "ready" else "blocked_unavailable",
                                 issues=[i for i in spec["plan"]["issues"] if i.get("operation") == op["id"]])
            elif pending or any(dep not in effective for dep in op["depends_on"]):
                result = outcome(op, "not_applied", "blocked_dependency", depends_on=op["depends_on"], relations=pending)
            elif any(r["status"] in ("unknown", "ambiguous", "stale_revision", "write_conflict") for r in run["results"].values()):
                result = outcome(op, "not_applied", "blocked_revision")
            elif not self._may_create(state["known"].get(op["id"]), op):
                result = self._existing(state, op, current, policy)
            elif op["writer"] not in policy["writers"]:
                result = outcome(op, "not_applied", "blocked_unavailable")
            elif op["writer"] == "ui":
                self._ask_ui(state, key, op, "create", current, effective, turn)
                return self._response(state, key)
            else:
                if turn is not None:
                    turn.before_api(op, getattr(self.backend, "prepare_edit", None))
                result = self._write(state, key, op, current, effective)
                if turn is not None:
                    turn.observed(op, result)
            run["results"][op["id"]] = result
            if result["write_status"] == "applied" and can_read_missing_with_ui(op, result.get("verification", {}), policy):
                self._ask_ui(state, key, op, "inspect", state["snapshot"], effective, turn)
                return self._response(state, key)
            self.journal.save(state, "operation_result", result)
            if state.get("intent") or not views_observed(state["snapshot"], monitored):
                blocked = {name for name, item in run["results"].items() if item["status"] != "verified"}
                for remaining in self._selected(state, run):
                    if remaining["id"] in run["results"]:
                        continue
                    deps = sorted(blocked.intersection(remaining["depends_on"]))
                    run["results"][remaining["id"]] = outcome(
                        remaining, "not_applied", "blocked_dependency" if deps else "blocked_revision",
                        depends_on=deps)
                    blocked.add(remaining["id"])
                self.journal.save(state, "group_waits_for_observation", {"key": key, "operations": sorted(blocked)})
                break
        response = self._response(state, key)
        if state.get("intent") or state.get("step"):
            return response
        # A later write in the group can expire a previous UI reading. At the
        # final revision ask only for the missing readback, never for a repeat write.
        stale = {item["id"] for item in response["operations"] if item["status"] == "stale"}
        if stale:
            snap = state["snapshot"]
            facts = self._known_for_plan(state, spec["plan"], snap, policy)
            bindings = {name: row["ref"] for name, row in facts.items() if row["status"] == "verified"}
            for op in self._selected(state, run):
                name = op["id"]
                fact = facts.get(name, {})
                if (name not in stale or not fact.get("ref") or
                        not can_read_missing_with_ui(op, fact.get("verification", {}), policy) or
                        not views_observed(snap, watched_views(spec["plan"], [op]), except_target=fact["ref"])):
                    continue
                rechecks = run.setdefault("panel_rechecks", {})
                if rechecks.get(name) != state["revision"]:
                    rechecks[name] = state["revision"]
                    self._ask_ui(state, key, op, "inspect", snap, bindings, turn)
                    return self._response(state, key)
        return response

    @staticmethod
    def _known_for_plan(state, plan, snap, policy):
        facts, bindings = {}, {}
        for op in plan["operations"]:
            entry = state["known"].get(op["id"], {})
            ref = entry.get("ref")
            if not ref or ref not in snap["objects"] or any(dep not in bindings for dep in op["depends_on"]):
                continue
            if any(entry["op"].get(k) != op.get(k) for k in ("op", "view", "params", "expected")):
                continue
            verification = measure(state, op, ref, snap, policy, entry.get("ui_evidence", []), bindings)
            status = verification["status"]
            if status == "verified":
                bindings[op["id"]] = ref
            elif entry["status"] == "stale":
                status = "stale"
            facts[op["id"]] = {"ref": ref, "status": status, "verification": verification}
        # A failed relation can invalidate a verified support in another view.
        # If a later relation uses that support, propagate again to a fixed point.
        changed = True
        while changed:
            changed = False
            relations = report_relations(state, plan, facts)
            for op in plan["operations"]:
                fact = facts.get(op["id"], {})
                if fact.get("status") != "verified":
                    continue
                invalid = pending_relations(op, plan, relations)
                if invalid or any(facts.get(dep, {}).get("status") != "verified" for dep in op["depends_on"]):
                    fact.update(status="stale", unverified_relations=invalid)
                    changed = True
        return facts

    def _existing(self, state, op, snap, policy):
        known = state["known"][op["id"]]
        if any(known["op"].get(k) != op.get(k) for k in ("op", "view", "params", "expected")):
            return outcome(op, "not_applied", "conflicting_binding", reason="existing_logical_id")
        ref = known.get("ref")
        if not ref or ref not in snap["objects"]:
            return outcome(op, "unknown", known["status"], candidates=known.get("candidates", []))
        verification = measure(state, op, ref, snap, policy, known.get("ui_evidence", []))
        known.update(status=verification["status"], verification=verification)
        return outcome(op, "applied", verification["status"], ref=ref, verification=verification, reused=True)

    def _write(self, state, key, op, before, bindings):
        intent = {"key": key, "logical": op["id"], "before": before, "ref": None, "bindings": bindings}
        reserve = getattr(self.backend, "reserve_reference", None)
        if reserve is not None:
            intent["expected_ref"] = reserve()
        state["intent"] = intent
        self.journal.save(state, "write_intent", {"id": op["id"], "key": key, "revision": state["revision"],
                                                  "scope_sha256": digest(scope(before))})
        try:
            write_args = {"reserved_ref": intent["expected_ref"]} if "expected_ref" in intent else {}
            if self.control is not None:
                ref = self.backend.create_checked(state["descriptor"], op, bindings, digest(scope(before)))
            else:
                ref = self.backend.create(state["descriptor"], op, bindings, **write_args)
            if isinstance(ref, str) and ref:
                intent["ref"] = ref
                self.journal.save(state, "writer_returned", {"id": op["id"], "ref": ref})
        except Exception as exc:
            intent["error"] = exc.code if isinstance(exc, CadError) else type(exc).__name__
            if isinstance(exc, CadError) and exc.code == "write_conflict":
                intent["conflict"] = exc.details
            if isinstance(exc, CadError) and exc.details.get("phase") == "before_write" and exc.details.get("write_status") == "not_applied":
                intent["preflight_refused"] = True
            self.journal.save(state, "writer_error", {"id": op["id"], "error": intent["error"]})
        try:
            after = self._read(state, state["plans"][state["runs"][key]["plan_id"]]["policy"])
        except Exception as exc:
            # Keep the durable intent. The next call must reconcile it before attempting any write.
            if intent.get("error") == "write_conflict":
                return self._publication_conflict(op, intent, post_read_error=type(exc).__name__)
            return outcome(op, "unknown", "unknown", reason="post_read_unavailable", error=type(exc).__name__)
        return self._reconcile(state, intent, after)

    @staticmethod
    def _publication_conflict(op, intent, **facts):
        details = intent.get("conflict", {})
        write = "not_applied" if details.get("write_status") == "not_applied" else "unknown"
        return outcome(op, write, "write_conflict", details=details, **facts)

    def _reconcile(self, state, intent, after, receipt=None):
        if intent.get("batch"):
            from .batch_workflow import reconcile
            return reconcile(self, state, intent, after)
        op, run = self._step_op(state, intent)
        policy = policy_of(state["plans"][run["plan_id"]]["policy"], state["policy"])
        before, ref = intent["before"], intent.get("ref")
        expected_ref = intent.get("expected_ref")
        receipt = receipt or intent.get("receipt")
        delta = compare_scope(before, after)
        self._refresh(state, after)
        known = {"op": op, "status": "unknown", "run": intent["key"], "before": before,
                 "reported_ref": ref, "expected_ref": expected_ref}
        result = outcome(op, "unknown", "unknown", delta=delta)
        # A returned ref plus an exact one-object addition lets the operator
        # read the new object's missing fields. It cannot authorize another
        # write, excuse a changed neighbour or prove absence after a timeout.
        monitored = watched_views(state["plans"][run["plan_id"]]["plan"], [op])
        identified = ref or expected_ref
        ignore = identified if identified and delta["added"] == [identified] else None
        views = after.get("views", state["descriptor"]["views"])
        written_scale = views.get(op["view"], {}).get("scale") if ignore else None
        complete = views_observed(before, monitored) and views_observed(after, monitored, except_target=ignore)
        if intent.get("preflight_refused"):
            result = outcome(op, "not_applied", intent["error"], reason="before_write", delta=delta)
        elif intent.get("error") == "write_conflict":
            result = self._publication_conflict(op, intent, delta=delta)
        elif not complete:
            result["reason"] = "scope_unobservable"
        elif context_changed(before, after, written_scale=written_scale) or delta["removed"] or delta["changed"]:
            result.update(status="stale_revision", reason="out_of_scope_change")
        elif len(delta["added"]) > 1:
            result.update(status="ambiguous", reason="additional_objects", candidates=delta["added"])
        elif not delta["added"]:
            if ref or digest(scope(before)) != digest(scope(after)):
                result["reason"] = "unexplained_state_change"
            else:
                result = outcome(op, "not_applied", "not_applied", delta=delta)
        else:
            candidate = delta["added"][0]
            obj = after["objects"][candidate]
            extra = ui_observations(receipt, candidate, op, policy, intent.get("step_revision"), state["revision"])
            verification = measure(state, op, candidate, after, policy, extra, intent.get("bindings"))
            if (obj.get("view") != op["view"] or (ref and ref != candidate)
                    or (expected_ref and expected_ref != candidate)):
                result.update(status="stale_revision", reason="unexpected_object_or_view")
            elif not identified and hasattr(self.backend, "reserve_reference"):
                # A legacy simulator intent can predate reservations. Its geometry
                # alone cannot distinguish a completed write from an editor's object.
                result.update(reason="unattributed_simulation_object", candidates=[candidate])
            elif not identified and verification["status"] != "verified":
                result.update(reason="new_object_not_uniquely_identified", verification=verification)
            else:
                known = {"op": op, "ref": candidate, "object": obj, "ui_evidence": extra,
                         "status": verification["status"], "verification": verification}
                result = outcome(op, "applied", verification["status"], ref=candidate,
                                 verification=verification, recovered=not bool(ref))
        known["status"] = result["status"]
        state["known"][op["id"]] = known
        run["last_revision"] = state["revision"]
        run["results"][op["id"]] = result
        state["intent"] = None
        self.journal.save(state, "reconciled", result)
        return result


    def resume(self, token, receipt):
        self._require_writer()
        nonempty(token, "token")
        if not isinstance(receipt, dict):
            raise CadError("invalid_receipt", "Нужны показания интерфейса в виде объекта.")
        with self.journal.gate():
            state = self.journal.load(self.journal.token_owner(digest(token)))
            step = state.get("step")
            if not step or not secrets.compare_digest(step["token"], token):
                raise CadError("invalid_token", "Этот шаг уже завершён или недействителен.")
            if self._expire(state):
                raise CadError("token_expired", "Срок запроса истёк. Требуется свежий осмотр участка.")
            if self.control is not None:
                try:
                    self.control.check(step["control_fence"])
                    if receipt.get("status") != "ui_unavailable":
                        self.backend.prepare_ui(state["descriptor"])
                except CadError:
                    self._abandon(state, step, "shared_handoff_lost")
                    raise
            if any(receipt.get(k) != step[k] for k in ("document_id", "instance", "view")):
                self._abandon(state, step, "receipt_scope")
                raise CadError("receipt_scope", "Документ, экземпляр или вид в ответе не совпадает с запросом.")
            if any(k in receipt and receipt[k] != step[k] for k in ("token", "revision", "operation")):
                self._abandon(state, step, "receipt_scope")
                raise CadError("receipt_scope", "Ответ ссылается на другую операцию или исходную редакцию.")
            op, run = self._step_op(state, step)
            policy = policy_of(state["plans"][run["plan_id"]]["policy"], state["policy"])
            if receipt.get("status") == "ui_unavailable":
                current = self._read(state, policy)
                self._refresh(state, current)
                if (receipt.get("started") is not False or current.get("complete") is not True
                        or digest(scope(current)) != digest(scope(step["before"]))):
                    self._abandon(state, step, "ui_unavailable")
                else:
                    result = outcome(op, "not_applied" if step["action"] == "create" else "applied", "ui_unavailable")
                    run["results"][op["id"]] = result
                    state["step"] = None
                    self.journal.save(state, "ui_unavailable", result)
                    self._release_window(step)
                return self._advance(state, step["key"], retry=False)
            ref = receipt.get("object_ref")
            if not isinstance(ref, str) or not ref or (step["action"] == "inspect" and ref != step["object_ref"]):
                self._abandon(state, step, "receipt_scope")
                raise CadError("receipt_scope", "Не указан объект, повторно выбранный для проверки.")
            current = self._read(state, policy)
            state["step"] = None
            if step["action"] == "inspect":
                self._resume_read(state, step, op, run, ref, current, receipt, policy)
            else:
                intent = {"key": step["key"], "logical": op["id"], "before": step["before"], "ref": ref,
                          "step_revision": step["revision"],
                          "receipt": receipt, "bindings": step["bindings"]}
                state["intent"] = intent
                self.journal.save(state, "ui_step_consumed", {"id": op["id"], "ref": ref, "action": "create"})
                simulate = getattr(self.backend, "observe_ui", None)
                if (self.backend.mode == "offline" and callable(simulate) and
                        digest(scope(current)) == digest(scope(step["before"])) and ref not in current["objects"]):
                    try:
                        simulate(state["descriptor"], op, step["bindings"], receipt)
                    except Exception as exc:
                        intent["error"] = exc.code if isinstance(exc, CadError) else type(exc).__name__
                        if isinstance(exc, CadError) and exc.code == "write_conflict":
                            intent["conflict"] = exc.details
                        self.journal.save(state, "ui_writer_error", {"operation": op["id"], "error":intent["error"]})
                try:
                    after = self._read(state, policy)
                except Exception as exc:
                    if intent.get("error") != "write_conflict":
                        raise
                    result = self._publication_conflict(op, intent, post_read_error=type(exc).__name__)
                    run["results"][op["id"]] = result
                    self.journal.save(state, "ui_publication_conflict", result)
                    return self._response(state, step["key"])
                self._reconcile(state, intent, after, receipt)
            self._release_window(step, uncertain=run["results"][op["id"]]["write_status"] == "unknown")
            return self._advance(state, step["key"], retry=False)

    def _resume_read(self, state, step, op, run, ref, current, receipt, policy):
        self._refresh(state, current)
        monitored = watched_views(state["plans"][run["plan_id"]]["plan"], [op])
        if digest(scope(current)) != digest(scope(step["before"])) or not views_observed(current, monitored, except_target=ref):
            self._abandon(state, step, "stale_revision")
            raise CadError("stale_revision", "Объект или соседние границы изменились во время осмотра.",
                           {"revision": state["revision"]})
        extra = ui_observations(receipt, ref, op, policy, step["revision"], state["revision"])
        known = state["known"][op["id"]]
        verification = measure(state, op, ref, current, policy, extra)
        known.update(status=verification["status"], verification=verification, ui_evidence=extra)
        result = outcome(op, "applied", verification["status"], ref=ref, verification=verification)
        run["results"][op["id"]] = result
        self.journal.save(state, "panel_observed", result)

    def _inspect_objects(self, state, snap, policy):
        report = {}
        for logical, known in state["known"].items():
            ref, op = known.get("ref"), known["op"]
            status = known["status"]
            if not ref or ref not in snap["objects"]:
                report[logical] = {"status": status if not ref else "stale", "ref": ref,
                                   "candidates": known.get("candidates", []), "verification": {"status": "partial"}}
                continue
            verification = measure(state, op, ref, snap, policy, known.get("ui_evidence", []))
            parents_ready = all(state["known"].get(dep, {}).get("status") == "verified" for dep in op["depends_on"])
            if status == "stale" and (not parents_ready or verification["status"] != "verified"):
                status = "stale"
            elif not parents_ready:
                status = "blocked_dependency"
            elif not views_observed(snap, {op["view"]}):
                status = "partial"
            else:
                status = verification["status"]
            known.update(status=status, verification=verification)
            if status == "verified":
                known["object"] = snap["objects"][ref]
            report[logical] = {"status": status, "ref": ref, "view": snap["objects"][ref]["view"],
                               "properties": snap["objects"][ref]["properties"], "verification": verification}
        plan = state["plans"].get(state["latest_plan"], {}).get("plan")
        if plan:
            facts = self._known_for_plan(state, plan, snap, policy)
            bindings = {name: f["ref"] for name, f in facts.items() if f["status"] == "verified"}
            for entry in report.values():
                entry["basis"] = "recorded_operation"
            for op in plan["operations"]:
                logical = op["id"]
                known = state["known"].get(logical, {})
                item = report.setdefault(logical, {"ref": known.get("ref"), "status": "not_applied"})
                item.update(plan_id=state["latest_plan"], basis="current_plan")
                fact = facts.get(logical)
                if fact is not None:
                    # Keep an incomplete inventory partial even if visible fields match.
                    if item["status"] != "partial" or fact["status"] != "verified":
                        item["status"] = fact["status"]
                    item["verification"] = fact["verification"]
                    if fact["status"] == "stale":
                        state["known"][logical]["status"] = "stale"
                        item["unverified_relations"] = fact.get("unverified_relations", [])
                    continue
                ref = known.get("ref")
                if ref and ref in snap["objects"]:
                    item["verification"] = measure(state, op, ref, snap, policy, bindings=bindings)
                    same = all(known["op"].get(k) == op.get(k) for k in ("op", "view", "params", "expected"))
                    item["status"] = "blocked_dependency" if same else "conflicting_binding"
                else:
                    item["verification"] = evaluate(op["expected"], op["required"], [], op["tolerances"])
        return report

    def inspect(self, document_id, targets=None, region=None, annotation_expect=None, *, summary=False):
        self._available()
        with self.journal.gate():
            state = self.journal.load(document_id)
            self._expire(state)
            policy = self._current_policy(state)
            if self.control is not None:
                self.control.publish(document=state["descriptor"]["path"], operation="Осмотр",
                                     state="Чтение объектов", owner=state["id"])
            snap = self._read(state, policy)
            if state["intent"]:
                self._reconcile(state, state["intent"], snap)
            elif state.get("edit_intent") and snap["_channel"] == "api":
                from .edit_workflow import reconcile_edit
                reconcile_edit(self, state, snap, policy)
            else:
                self._refresh(state, snap)
            # Expired/foreign-scope UI tokens need a complete new inspection before a
            # later retry. An identical old object cannot stand in for a new one.
            if not state["step"] and snap.get("complete") is True:
                for logical, known in list(state["known"].items()):
                    if known["status"] != "unknown" or not known.get("before") or not known.get("run"):
                        continue
                    prior = state["runs"][known["run"]]["results"].get(logical, {})
                    if prior.get("reason") in ("token_expired", "receipt_scope", "scope_unobservable",
                                               "new_object_not_uniquely_identified"):
                        self._reconcile(state, {"key": known["run"], "logical": logical, "before": known["before"],
                                                "ref": known.get("reported_ref"),
                                                "expected_ref": known.get("expected_ref")}, snap)
            report = self._inspect_objects(state, snap, policy)
            plan = state["plans"].get(state["latest_plan"], {}).get("plan", {})
            relations = report_relations(state, plan, report)
            if targets is not None and (not isinstance(targets, (list, tuple)) or
                                        not all(isinstance(t, str) for t in targets)):
                raise CadError("invalid_targets", "Идентификаторы объектов передаются списком строк.")
            raw = snap["objects"]
            selection_complete = snap.get("complete") is True
            preview = None
            warnings = list(snap.get("warnings", []))
            if region is not None:
                region = normalize_region(region, snap.get("views", state["descriptor"]["views"]))
                scoped = {ref: obj for ref, obj in raw.items() if obj.get("view") == region["view"] and
                          region_intersects(obj, region["bounds"]) is not False}
                if any(region_intersects(obj, region["bounds"]) is None for obj in scoped.values()):
                    selection_complete = False
                    warnings.append("Для части объектов границы в координатах вида недоступны.")
                raw = scoped
                report = {k: v for k, v in report.items() if v.get("ref") in scoped}
                preview = self._preview(state, region, policy, snap)
            if targets is not None:
                report = {name: report[name] if name in report else
                          ({"ref": name, **raw[name], "status": "observed"} if name in raw else
                           {"status": "unknown_target", "id": name}) for name in targets}
                refs = {v.get("ref") for v in report.values()}
                selection_complete = selection_complete and all(ref in raw for ref in refs)
                raw = {k: v for k, v in raw.items() if k in refs}
            annotations = annotation_summary(raw)
            annotation_check = check_annotations(annotations, annotation_expect, selection_complete) if annotation_expect is not None else None
            self.journal.save(state, "inspected", {"revision": state["revision"], "targets": targets, "region": region})
            result = {"status": "inspected", "document_id": document_id, "revision": state["revision"],
                      "plan_id":state.get("latest_plan"),
                      "objects": report, "scope_objects": raw, "relations": relations, "warnings": warnings,
                      "annotation_summary": annotations,
                      "scope_complete": snap.get("complete") is True,
                      "inventory_complete": snap.get("inventory_complete") is True, "mode": self.backend.mode}
            result.update({k: snap[k] for k in ("source", "collections", "active_view", "modified", "views", "sheets")
                           if k in snap})
            result.update(selection_complete=selection_complete, unobserved_refs=snap.get("unobserved_refs", []))
            if summary:
                index = {}
                for ref, row in raw.items():
                    kind = row["properties"].get("native_type", "unknown")
                    index.setdefault(row.get("view"), {}).setdefault(kind, []).append(ref)
                result["scope_index"] = index
                result["object_count"] = len(raw)
                result["objects"] = {name: {k: item[k] for k in ("ref", "status") if k in item}
                                     for name, item in report.items()}
                del result["scope_objects"]
                result.pop("collections", None)
            if preview is not None:
                result["preview"] = preview
            if annotation_check is not None:
                result["annotation_check"] = annotation_check
            return result

    def _preview(self, state, region, policy, snap):
        if "image" not in policy["readers"]:
            return {"status": "unavailable", "reason": "image_forbidden", "region": region}
        if self.backend.mode == "offline" and region.get("quality") == "native":
            return {"status": "unavailable", "reason": "native_raster_required", "region": region}
        # The live native renderer can use COM. It must be explicitly permitted even
        # when the output itself is an image. A separate UI-only reader is optional.
        via = "render_region" if "api" in policy["readers"] or self.backend.mode == "offline" else "render_region_ui"
        render = getattr(self.backend, via, None)
        if not callable(render):
            return {"status": "unavailable", "reason": "renderer_unavailable", "region": region}
        try:
            preview = render(state["descriptor"], region)
            after = self._read(state, policy)
        except (CadError, OSError) as exc:
            return {"status": "unavailable", "reason": getattr(exc, "code", type(exc).__name__),
                    "message": str(exc), "region": region}
        if digest(scope(after)) != digest(scope(snap)):
            self._refresh(state, after)
            raise CadError("stale_revision", "Участок изменился в процессе получения изображения.",
                           {"revision": state["revision"]})
        return {**preview, "revision": state["revision"]}

    def layout(self, document_id, object_refs, expected_revision=None, clearance_mm=2., max_neighbors=25):
        from .layout_check import read_scope, summarize, validate_request

        validate_request(object_refs, clearance_mm, max_neighbors)
        self._available()
        with self.journal.gate():
            state = self.journal.load(document_id)
            policy = self._current_policy(state)
            reader = getattr(self.backend, "read_bounds", None)
            if "api" not in policy["readers"] or not callable(reader):
                raise CadError("layout_unavailable", "Для сравнения габаритов требуется разрешённое чтение через API7.")
            snap = self._read(state, policy)
            self._refresh(state, snap)
            if expected_revision is not None and expected_revision != state["revision"]:
                raise CadError("stale_revision", "Редакция документа изменилась. Нужен свежий осмотр.",
                               {"revision": state["revision"]})
            candidates, refs_by_view = read_scope(snap, object_refs)
            measured = reader(state["descriptor"], refs_by_view)
            after = self._read(state, policy)
            if digest(scope(after)) != digest(scope(snap)):
                self._refresh(state, after)
                raise CadError("stale_revision", "Чертёж изменился во время измерения габаритов.",
                               {"revision": state["revision"]})
            return {"document_id": document_id, "revision": state["revision"],
                    **summarize(snap, candidates, measured, object_refs, clearance_mm, max_neighbors)}

    def checkpoint(self, document_id, destination, expected_revision):
        self._require_writer()
        self._available()
        with self.journal.gate():
            state = self.journal.load(document_id)
            self._expire(state)
            if state["step"] or state["intent"] or state.get("edit_intent"):
                raise CadError("writer_busy", "Сначала завершите действие и сверьте изменённый участок.")
            self._window_free(state)
            policy = self._current_policy(state)
            before = self._read(state, policy)
            self._refresh(state, before)
            self._require_revision(state, expected_revision, archiving=True)
            path = self._location(nonempty(destination, "destination"))
            manifest_path = path.with_name(path.name + ".manifest.json")
            if path == self._location(state["descriptor"]["path"]) or path.exists() or manifest_path.exists():
                raise CadError("file_exists", "Для копии и манифеста нужны новые имена.")
            exporter = (self.backend.checkpoint if "api" in policy["readers"] and "api" in policy["writers"]
                        else getattr(self.backend, "checkpoint_ui", None))
            if self.backend.mode == "offline":
                exporter = self.backend.checkpoint
            if not callable(exporter):
                raise CadError("ui_unavailable", "Сохранение копии через разрешённый канал недоступно.")
            path.parent.mkdir(parents=True, exist_ok=True)
            # Preserve the complete CAD extension in the staging name for native SaveCopy.
            staging = path.with_name(".mcp-" + uuid.uuid4().hex + "-" + path.name)
            manifest_stage = None
            published = []
            try:
                self._available()
                exported = exporter(state["descriptor"], str(staging))
                basis = {"basis": exported["basis"]} if isinstance(exported, dict) and "basis" in exported else {}
                if not staging.is_file() or staging.stat().st_size == 0:
                    raise CadError("checkpoint_failed", "Исполнитель не создал непустую отдельную копию.")
                after = self._read(state, policy)
                self._refresh(state, after)
                saved_scope = scope(before)
                checkpoint_saved_document = not state["descriptor"].get("shared_document")
                if checkpoint_saved_document and before.get("modified") is True and after.get("modified") is False:
                    saved_scope["modified"] = False
                if (checkpoint_saved_document and before.get("source") == after.get("source") == "kompas_api7" and after.get("modified") is False
                        and "change_stamp" in before and "change_stamp" in after):
                    # Native checkpoint calls Save. Its new save date is expected,
                    # but the observed geometry, sheets and active identity must still match.
                    saved_scope["change_stamp"] = after["change_stamp"]
                if digest(saved_scope) != digest(scope(after)) or after.get("inventory_complete") is not True:
                    raise CadError("stale_revision", "Состояние участка изменилось во время сохранения.",
                                   {"revision": state["revision"]})
                self._inspect_objects(state, after, policy)
                checksum = file_hash(staging)
                saved = {"sha256": checksum, "known": state["known"], "plans": state["plans"],
                         "latest_plan": state["latest_plan"], "policy": policy}
                from .edit_workflow import reserved_edit_keys
                if edit_keys := reserved_edit_keys(state):
                    saved["reserved_edit_keys"] = edit_keys
                if state.get("reserved_run_keys"):
                    from .recovery import reserved_keys
                    saved["reserved_run_keys"] = reserved_keys(state)
                manifest = {**basis, "format": "kompas-mcp24-checkpoint/1", "document_id": document_id,
                            "source": state["descriptor"]["path"], "path": str(path), "mode": self.backend.mode,
                            "instance": state["descriptor"]["instance"], "revision": state["revision"],
                            "input_revision": expected_revision, "policy": policy,
                            "scope_complete": after["complete"], "inventory_complete": after["inventory_complete"],
                            "warnings": after.get("warnings", []),
                            "sha256": checksum, "plan_id": state["latest_plan"],
                            "bindings": {k: {"ref": v.get("ref"), "status": v["status"],
                                             "object": v.get("object")} for k, v in state["known"].items()},
                            "journal": self.journal.history(document_id)}
                with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, delete=False,
                                                 prefix=".mcp-manifest-") as stream:
                    manifest_stage = Path(stream.name)
                    json.dump(manifest, stream, ensure_ascii=False, allow_nan=False, indent=2)
                    stream.flush()
                    os.fsync(stream.fileno())
                saved["manifest_sha256"] = file_hash(manifest_stage)
                for src, dst in ((staging, path), (manifest_stage, manifest_path)):
                    os.link(src, dst)  # atomic exclusive publication
                    published.append((src, dst))
                self.journal.save(state, "checkpoint", {"path": str(path), "sha256": checksum,
                                                       "revision": expected_revision},
                                  checkpoint=(self._address(path), saved))
            except BaseException:
                for src, dst in reversed(published):
                    if dst.exists() and src.samefile(dst):
                        dst.unlink()
                raise
            finally:
                staging.unlink(missing_ok=True)
                if manifest_stage:
                    manifest_stage.unlink(missing_ok=True)
            return {**basis, "status": "checkpoint_saved", "document_id": document_id, "revision": state["revision"],
                    "scope_complete": after["complete"], "inventory_complete": after["inventory_complete"],
                    "warnings": after.get("warnings", []),
                    "path": str(path), "destination": str(path), "sha256": checksum,
                    "manifest": str(manifest_path), "plan_id": state["latest_plan"]}


def region_intersects(obj, bounds):
    """Conservative envelope; unidentified geometry is returned as unlocalized."""
    import math
    props = obj["properties"]
    kind = props.get("native_type")
    def point(p):
        return isinstance(p, (list, tuple)) and len(p) == 2 and all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in p)
    envelope = obj.get("bounds", props.get("bounds"))
    if not isinstance(envelope, (list, tuple)) or len(envelope) != 4 or not point(envelope[:2]) or not point(envelope[2:]):
        if kind in ("circle", "arc"):
            arc = props.get("through", {}) if kind == "arc" else props
            if not isinstance(arc, dict):
                return None
            center, radius = arc.get("center"), arc.get("radius")
            if not point(center) or not isinstance(radius, (int, float)) or radius < 0 or not math.isfinite(radius):
                return None
            x, y = center
            envelope = (x - radius, y - radius, x + radius, y + radius)
        elif kind == "rectangle" and point(props.get("origin")):
            if not all(type(props.get(k)) in (int, float) and math.isfinite(props[k])
                       for k in ("angle_deg", "width", "height")):
                return None
            a = math.radians(props["angle_deg"])
            x, y = props["origin"]
            dx, dy = props["width"] * math.cos(a), props["width"] * math.sin(a)
            hx, hy = -props["height"] * math.sin(a), props["height"] * math.cos(a)
            xs, ys = (x, x + dx, x + hx, x + dx + hx), (y, y + dy, y + hy, y + dy + hy)
            envelope = (min(xs), min(ys), max(xs), max(ys))
        elif kind == "line" and point(props.get("start")) and point(props.get("end")):
            xs, ys = zip(props["start"], props["end"])
            envelope = (min(xs), min(ys), max(xs), max(ys))
        else:
            return None
    return not (envelope[2] < bounds[0] or envelope[3] < bounds[1] or
                envelope[0] > bounds[2] or envelope[1] > bounds[3])
