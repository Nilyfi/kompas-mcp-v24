"""Durable, consent-bound handoffs for commands described by the v24 catalog."""

import json
import math
import secrets
import time
import uuid
from pathlib import Path

from .common import CadError, digest
from .geometry import arc_contains, is_number, is_point
from .journal import encode, same_address, unresolved, window_key
from .ui_panel import CREATE_NOTES, panel_plan, remote
from .workflow import nonempty
from .workflow_observations import compare_scope, context_changed, scope, views_observed


TOKEN_PREFIX = "ui-command:"
LIVE_SECONDS = 300
CONTEXTS = {
    "drawing": {"2d", "drawing"}, "fragment": {"2d", "fragment"},
    "part": {"3d", "part"}, "assembly": {"3d", "assembly"},
    "specification": {"specification"}, "text": {"text", "textual"},
}
_TARGET_KEYS = ("path", "instance", "pid", "hwnd", "frame_hwnd", "document_ref", "document_uid",
                "binding", "document_type")


def _same_value(actual, expected):
    if type(actual) in (int, float) and type(expected) in (int, float):
        try:
            return actual == expected or math.isclose(actual, expected, rel_tol=0, abs_tol=1e-6)
        except OverflowError:
            return False
    if isinstance(actual, list) and isinstance(expected, list) and len(actual) == len(expected):
        return all(_same_value(a, b) for a, b in zip(actual, expected))
    if isinstance(actual, dict) and isinstance(expected, dict) and actual.keys() == expected.keys():
        return all(_same_value(actual[key], value) for key, value in expected.items())
    return type(actual) is type(expected) and actual == expected


def _check(kind, properties, name, value):
    observed = properties.get(name)
    if name == "base_ref" and kind in ("datum_base", "roughness") and name in properties:
        # A successfully read null BaseObject means a free symbol. An absent key
        # means the adapter could not observe the association at all.
        return "matched" if _same_value(observed, value) else "mismatch"
    if observed is None:
        return "unknown"
    if kind == "arc" and name == "through" and is_point(value):
        on_arc = arc_contains(observed, value, 1e-6)
        if on_arc is None:
            return "unknown"
        return "matched" if on_arc else "mismatch"
    if name.endswith("_deg") and is_number(observed) and is_number(value):
        return "matched" if abs(math.remainder(observed % 360 - value % 360, 360)) <= 1e-6 else "mismatch"
    if name in ("dimension_label", "dimension_layout") and isinstance(value, dict):
        if not value or not isinstance(observed, dict) or not observed.keys() >= value.keys():
            return "unknown"
        observed = {key: observed[key] for key in value}
    return "matched" if _same_value(observed, value) else "mismatch"


def _bind_existing(expect, before, view):
    """Resolve the actual edit / removal before asking the human to hand over."""
    if not expect or expect["effect"] == "added":
        return expect
    requested = expect.get("object_ref")
    if not before["inventory_complete"]:
        raise CadError("scope_unobservable", "Для выбора объекта нужен полный перечень ссылок чертежа.")
    matches = []
    for ref, row in before["objects"].items():
        if requested and ref != requested:
            continue
        props = row["properties"]
        if (expect["native_type"] == "dimension" and "kind" in expect["properties"]
                and props.get("kind") != expect["properties"]["kind"]):
            continue
        if (props.get("native_type") == expect["native_type"] and
                before["views"].get(row.get("view"), {}).get("native_view") == view):
            matches.append(ref)
    if len(matches) != 1:
        raise CadError("invalid_target", "Укажите expect.object_ref объекта нужного типа в активном виде.",
                       {"matches": len(matches), "view": view})
    ref = matches[0]
    if expect["effect"] == "removed":
        props = before["objects"][ref]["properties"]
        if any(_check(expect["native_type"], props, key, value) != "matched"
               for key, value in expect["properties"].items()):
            raise CadError("invalid_target", "Свойства удаляемого объекта не подтверждены.", {"object_ref": ref})
    return {**expect, "object_ref": ref}


def _selection(before, ref, fields=()):
    selected = before["objects"][ref]
    locators = {"native_type", "type_number", "layer", "position", "origin", "center", "start", "end",
                "radius", "text", "label_position", "shelf", "shelf_start", "base_ref", "target", *fields}
    return {**selected, "ref": ref, "properties": {
        key: value for key, value in selected["properties"].items() if key in locators}}


def _support(expect, before, view):
    kind, properties = expect["native_type"], expect["properties"]
    if kind in ("datum_base", "roughness"):
        ref = properties.get("base_ref")
    elif kind in ("dimension", "center_mark"):
        ref = properties.get("target")
    else:
        return None
    if ref is None:
        return None
    support = before["objects"].get(ref) if isinstance(ref, str) else None
    if (not support or ref == expect.get("object_ref") or not before["inventory_complete"] or
            before["views"].get(support.get("view"), {}).get("native_view") != view):
        raise CadError("invalid_target", "Для опоры укажите ссылку из cad_inspect в активном виде.", {"ref": ref})
    return _selection(before, ref)


def _extra_changes(kind, changed, expected, original, observed):
    """Distinguish derived readings from unrelated edits on the same entity."""
    extra = set(changed) - expected.keys()
    if kind == "drawing_text" and "text_runs" in extra:
        def untouched_runs(props):
            return [[{k: v for k, v in run.items() if k not in expected} for run in line]
                    for line in props.get("text_runs", ())]
        if untouched_runs(original) == untouched_runs(observed):
            extra.discard("text_runs")
    elif (kind == "dimension" and original.get("kind") == "linear"
          and original.get("dimension_layout", {}).get("text_placement") == "automatic"
          and "line_offset_mm" in original and "line_offset_mm" in observed
          and _same_value(original["line_offset_mm"], observed["line_offset_mm"])
          and "position" in observed and "position" in original and "dimension_label" in expected):
        extra.discard("position")
    elif kind == "remote_element":
        if expected.keys() & {"diameter", "radius"}:
            extra -= {"diameter", "radius"}
        if "shelf_direction" in expected:
            extra.discard("shelf_angle_deg")
    elif kind == "view_arrow" and "direction_deg" in expected:
        extra.discard("end")
    for key in ("dimension_label", "dimension_layout"):
        if key in changed and isinstance(expected.get(key), dict):
            left = original.get(key) or {}
            right = observed.get(key) or {}
            extra.update(f"{key}.{field}" for field in (left.keys() | right.keys()) - expected[key].keys()
                         if not _same_value(left.get(field), right.get(field)))
    return sorted(extra)


def _readback(record, target, new, receipt):
    previous = record["target"]
    old = record["before"]
    details = {
        "basis": "kompas_api7_snapshot" if new is not None else "kompas_document_state",
        "document_change_observed": any(previous[k] != target[k] for k in ("modified", "change_stamp", "disk")),
        "active_view_before": previous.get("view"), "active_view_after": target.get("view"),
        "modified_before": previous["modified"], "modified_after": target["modified"],
        "change_stamp_before": previous["change_stamp"], "change_stamp_after": target["change_stamp"],
        "file_stamp_before": previous["disk"], "file_stamp_after": target["disk"],
        "evidence_ref": f"ui-command:{record['id']}:independent-readback",
    }
    if new is None:
        return ("partial" if details["document_change_observed"] else "unknown"), "document_state_only", details
    delta = compare_scope(old, new)
    effects = {ref for key in ("added", "changed") for ref in delta[key]}
    details.update(delta=delta, objects={ref: new["objects"][ref] for ref in sorted(effects)},
                   removed_objects={ref: old["objects"][ref] for ref in delta["removed"]},
                   inventory_complete=old["inventory_complete"] and new["inventory_complete"],
                   warnings=new.get("warnings", []))
    if remote(record["card"]):
        details["designation"] = {ref: item for ref, item in details["objects"].items()
                                  if item["properties"].get("native_type") == "remote_element"}
        details["new_views"] = sorted(set(new.get("views", {})) - set(old.get("views", {})))
    if receipt["status"] in ("cancelled", "ui_unavailable"):
        if (old["complete"] and new["complete"] and not details["document_change_observed"]
                and scope(old) == scope(new)):
            return receipt["status"], "no_observed_changes", details
        return "needs_review", "cancellation_result_unconfirmed", details
    expect = record["expect"]
    if expect is None:
        changed = bool(effects or delta["removed"] or details["document_change_observed"] or context_changed(old, new))
        return ("partial" if changed else "unknown"), "no_independent_expected_properties", details
    refs = delta[expect["effect"]]
    if expect.get("object_ref") and refs and expect["object_ref"] not in refs:
        details["expected_object_ref"] = expect["object_ref"]
        return "needs_review", "unexpected_object_ref", details
    if len(refs) != 1:
        return ("needs_review" if any(delta.values()) else "unknown"), "expected_effect_not_unique", details
    ref = refs[0]
    details["object_ref"] = ref
    item = (old if expect["effect"] == "removed" else new)["objects"][ref]
    fields = {"native_type": expect["native_type"], **expect["properties"]}
    observed = item["properties"]
    details["checks"] = {name: {"expected": value, "observed": observed.get(name),
                                "status": _check(expect["native_type"], observed, name, value)}
                         for name, value in fields.items()}
    if expect["effect"] == "changed":
        prior = old["objects"][ref]
        original = prior["properties"]
        if (prior.get("stable_id") != item.get("stable_id") or prior.get("view") != item.get("view")
                or any(original.get(k) != observed.get(k) for k in ("native_type", "type_number"))):
            return "needs_review", "object_identity_changed", details
        details["changed_fields"] = sorted(k for k in original.keys() | observed.keys()
                                           if k not in original or k not in observed
                                           or not _same_value(original[k], observed[k]))
    statuses = {row["status"] for row in details["checks"].values()}
    if "mismatch" in statuses:
        return "needs_review", "geometry_differs_from_expectation", details
    if "unknown" in statuses:
        return "partial", "expected_properties_unreadable", details
    if expect["effect"] == "changed":
        if not expect.get("object_ref") or not expect["properties"]:
            return "partial", "edit_not_bound_to_expected_properties", details
        prior_checks = {_check(expect["native_type"], original, key, value)
                        for key, value in expect["properties"].items()}
        if "mismatch" not in prior_checks:
            if "unknown" in prior_checks:
                return "partial", "initial_properties_unreadable", details
            return "needs_review", "requested_properties_already_matched", details
        extra = _extra_changes(expect["native_type"], details["changed_fields"], expect["properties"],
                               original, observed)
        if extra:
            details["other_changed_fields"] = extra
            return "partial", "additional_properties_changed", details
    if record.get("unchecked_fields"):
        details["unchecked_fields"] = record["unchecked_fields"]
        return "partial", "panel_fields_not_verified", details
    relevant_view = item.get("view")
    old_view = old.get("views", {}).get(relevant_view, {})
    # If the reader saw every requested field, only the matched entity's extra
    # unreadable properties can be excluded. No unobserved sibling is ignored.
    layout_scale = old_view.get("scale") if expect["effect"] == "added" else None
    if (old_view.get("native_view") != previous.get("view") or previous.get("view_ref") != target.get("view_ref") or
            sum(map(len, delta.values())) != 1 or context_changed(old, new, written_scale=layout_scale) or
            (expect["effect"] == "changed" and
             (ref in old.get("unobserved_refs", ()) or ref in new.get("unobserved_refs", ()))) or
            not views_observed(old, except_target=ref) or not views_observed(new, except_target=ref)):
        return "partial", "requested_fields_match_with_unverified_scope", details
    return "verified", "independently_read_expected_properties", details


class CommandSession:
    """The journal owns tokens and claims. SharedControl owns human consent."""

    def __init__(self, workflow, catalog):
        self.workflow, self.catalog = workflow, catalog
        self.journal, self.control = workflow.journal, workflow.control

    def _table(self):
        with self.journal.connection() as conn:
            conn.execute("CREATE TABLE IF NOT EXISTS ui_commands "
                         "(id TEXT PRIMARY KEY, token_hash TEXT UNIQUE, record TEXT NOT NULL)")

    def _load(self, operation_id=None, token=None):
        with self.journal.connection() as conn:
            column, value = ("id", operation_id) if token is None else ("token_hash", digest(token))
            row = conn.execute(f"SELECT record FROM ui_commands WHERE {column}=?", (value,)).fetchone()
        return json.loads(row[0]) if row else None

    def _save(self, record):
        with self.journal.connection() as conn:
            conn.execute("INSERT INTO ui_commands VALUES (?,?,?) ON CONFLICT(id) DO UPDATE "
                         "SET token_hash=excluded.token_hash,record=excluded.record",
                         (record["id"], record.get("token_hash"), encode(record)))
            claim_id = TOKEN_PREFIX + record["id"]
            if record.get("claim"):
                target = record["target"]
                instance = window_key({"mode": "shared", **target})
                conn.execute("INSERT OR REPLACE INTO coordination.claims VALUES (?,?,?,?,?,?,?)",
                             (self.journal.owner, claim_id, record["address"], "shared", instance,
                              "ui_command", None))
            else:
                conn.execute("DELETE FROM coordination.claims WHERE owner=? AND doc=?",
                             (self.journal.owner, claim_id))

    def _guard_window(self, address, descriptor, document_id=None):
        if descriptor is not None:
            self.workflow._window_free({"address": address, "descriptor": descriptor, "id": document_id})
        else:
            self.journal.guard_other_journals("shared", address=address)
            if any(not self.workflow._expire(state) for state in self.journal.active_steps("shared")):
                raise CadError("window_busy", "Сначала завершите выданный шаг в окне КОМПАС.")
        with self.journal.connection() as conn:
            claims = conn.execute("SELECT address,kind FROM coordination.claims WHERE owner=? AND mode='shared'",
                                  (self.journal.owner,)).fetchall()
        for other_address, kind in claims:
            if kind == "ui_command":
                raise CadError("window_busy", "Окно уже передано другой команде.")
            if same_address(address, other_address):
                raise CadError("recovery_required", "Сначала сверьте предыдущее действие в этом документе.")

    def _observe(self, path, state, binding=None):
        descriptor = state["descriptor"] if state is not None else {}
        policy = self.workflow._current_policy(state) if state is not None else None
        if policy is not None:
            if "ui" not in policy["writers"]:
                raise CadError("ui_unavailable", "Редакция документа не разрешает запись через интерфейс.")
            if "api" not in policy["readers"]:
                raise CadError("ui_unavailable", "Политика документа должна разрешать независимое чтение через API.")
        backend = self.workflow.backend
        target = backend.observe_ui_target(path, descriptor.get("document_uid"), binding)
        if state is None:
            return target, None, digest([target[key] for key in _TARGET_KEYS] +
                                        [target.get(k) for k in ("view", "view_ref", "modified", "change_stamp", "disk")])
        if (target.get("document_type") != "drawing" or type(target.get("view")) is not int or
                any(target.get(key) != descriptor.get(key) for key in ("path", "instance", "pid", "document_uid"))):
            raise CadError("stale_document", "Целевая вкладка не соответствует зарегистрированному CDW.")
        snap = self.workflow._read(state, policy)
        again = backend.observe_ui_target(path, descriptor["document_uid"], target["binding"])
        matching = [view for view in snap.get("views", {}).values() if view.get("native_view") == target["view"]]
        if (target != again or len(matching) != 1 or snap.get("active_view") != target["view"]
                or matching[0].get("native_ref") not in (None, target.get("view_ref"))):
            raise CadError("stale_revision", "Между проверкой окна и чтением изменились документ или вид.")
        self.workflow._refresh(state, snap)
        return target, snap, state["revision"]

    def _target(self, document_id, path):
        if bool(document_id) == bool(path):
            raise CadError("invalid_target", "Укажите document_id присоединённого CDW или полный путь открытого документа.")
        if document_id:
            state = self.journal.load(document_id)
            descriptor = state["descriptor"]
            if descriptor["mode"] != "shared" or descriptor.get("shared_document") is not True:
                raise CadError("ui_target_unavailable", "Откройте CDW видимой вкладкой и зарегистрируйте через attach.")
            if state.get("step") or state.get("intent") or state.get("edit_intent") or unresolved(state):
                raise CadError("recovery_required", "Сначала завершите или проверьте прежнюю операцию над CDW.")
            return descriptor["path"], state
        raw = Path(nonempty(path, "path"))
        if not raw.is_absolute() or any(":" in segment for segment in raw.parts[1:]):
            raise CadError("invalid_path", "Укажите полный путь открытого документа.")
        path = self.workflow._location(raw)
        if path.suffix.casefold() == ".cdw":
            raise CadError("document_id_required", "Для CDW используйте document_id, выданный cad_document(attach).")
        return str(path), None

    @staticmethod
    def _step(record, card, target, revision, fields):
        sections = card.get("sections") or []
        launch = card.get("launch_paths") or []
        instruction = (f"В указанной вкладке запустите «{card['title']}» по пути из справки "
                       "или через поиск в Главном меню, сверив раздел. Если путь или контекст не совпадает, "
                       "сообщите ui_unavailable. Внесите заданные значения в доступные поля, "
                       "завершите штатную команду и верните отчёт о фактическом исходе.")
        expect = record["expect"]
        context = {}
        if record["before"] is not None:
            name, view = next((name, v) for name, v in record["before"]["views"].items()
                              if v.get("native_view") == target["view"])
            context.update(view_context={**view, "name": name, "frame": "view_mm", "view_ref": target.get("view_ref")})
            if expect and (support := _support(expect, record["before"], target["view"])):
                context["support_object"] = support
        if expect and expect["effect"] in ("changed", "removed"):
            ref = expect["object_ref"]
            context["target_object"] = _selection(record["before"], ref, expect["properties"])
            action = ("Измените параметры выбранного объекта и завершите редактирование."
                      if expect["effect"] == "changed" else "Удалите только выбранный объект.")
            if expect["effect"] == "changed" and card["tool_id"] == "kompas_ru-ru:cm_text.html":
                action = ("Дважды щёлкните нужную надпись. Измените текст или его оформление. Для переноса "
                          "используйте «Редактировать размещение» и задайте точку привязки заново. "
                          "Подтвердите изменения кнопкой «Создать объект».")
                context["edit_source"] = "https://help.ascon.ru/KOMPAS/24/ru-RU/563_67_1_1_redaktirovanie_poloz.html"
            instruction = (f"Сверьте вид и текущие свойства объекта {ref} по target_object. "
                           "При неоднозначности остановитесь и верните ui_unavailable. "
                           f"{action} Не создавайте новый объект.")
        elif remote(card):
            instruction = ("Черчение → Обозначения → Выносной элемент. Укажите центр. Выберите форму и размеры "
                           "контура, настройте текст, автосортировку и направление полки. Указание точки начала "
                           "полки создаёт обозначение. Для числового сопоставления используйте мм и координаты "
                           "текущего вида, учитывая единицы документа при вводе. "
                           "Завершите автоматически открывшуюся команду нового вида "
                           "или разместите связанный вид, если это предусмотрено заданием.")
        elif card["tool_id"] in CREATE_NOTES:
            instruction = f"Вызовите команду по launch_paths. {CREATE_NOTES[card['tool_id']]}"
        return {**context, "operation_id": record["id"], "tool_id": card["tool_id"], "command": card["title"],
                "expect": expect, "unchecked_fields": record["unchecked_fields"],
                "section": sections, "launch_paths": launch, "instruction": instruction,
                "catalog_contexts": card.get("contexts") or [],
                "source": card.get("source"), "parameter_status": card.get("parameter_status"),
                "fields": fields, "parameters": record["input"]["parameters"], "related": card.get("related", []),
                "document_id": record["input"]["document_id"], "path": target["path"],
                "tab": Path(target["path"]).name,
                "document_type": target["document_type"], "instance": target["instance"], "pid": target["pid"],
                "hwnd": target["hwnd"], "frame_hwnd": target["frame_hwnd"], "view": target["view"], "revision": revision,
                "handoff": "computer_use", "resume": "cad_resume",
                "before_input": "Проверьте PID, HWND, вкладку, вид и передачу окна в cad_activity. "
                                "Сверьте единицы документа с координатами в мм вида. При вводе человека "
                                "или потере фокуса прекратите ввод. Для начатого шага используйте cad_resume.",
                "readback_scope": ("Объекты текущего CDW, доступные через API7, и изменившиеся виды."
                                   if record["input"]["document_id"] else
                                   "Состояние текущего документа и метка файла. Геометрия не проверяется."),
                "receipt_fields": ["status", "operation_id", "instance", "revision", "view",
                                   "document_id" if record["input"]["document_id"] else "path"]}

    def _approval(self, record):
        request = self.control.status()["request"]
        if request is None:
            return None
        request_id = record.get("request_id")
        if request_id is not None:
            return request if request["id"] == request_id else None
        # A server may stop after SharedControl.request commits and before its ID
        # reaches the journal. The complete scope can still identify that request.
        return request if all(request[key] == value for key, value in record["scope"].items()) else None

    def _cancel_approval(self, record):
        request = self._approval(record)
        if request is not None:
            self.control.cancel(request["id"])

    def _result(self, record, *, request=None, handoff=False):
        result = record.get("result")
        if result is not None:
            result = {**result, "window_release_pending": bool(record.get("claim"))}
            if record.get("claim") and request is not None:
                result["request"] = request
            return result
        public = {"operation_id": record["id"], "status": record["phase"], "step": record["step"]}
        if request is not None:
            public["request"] = request
        if handoff:
            public["token"] = record["token"]
        return public

    def _terminal(self, record, status, reason, *, window_uncertain=False, **extra):
        record["result"] = {"operation_id": record["id"], "status": status, "reason": reason,
                            "automatic_retry": False, "tool_id": record["input"]["tool_id"],
                            "path": record["step"]["path"], "document_id": record["input"]["document_id"],
                            "source": record["step"]["source"], **extra}
        record["phase"] = "terminal"
        record["window_uncertain"] = window_uncertain
        record.pop("token", None)
        self._save(record)
        self._release(record)
        return self._result(record, request=self._approval(record) if record.get("claim") else None)

    def _release(self, record):
        if record.get("fence"):
            self.control.finish(record["fence"], uncertain=record["window_uncertain"])
        if not record.get("claim"):
            return
        request = self._approval(record)
        if request and request["state"] in ("active", "stopping", "stale", "uncertain"):
            return
        if request and request["state"] in ("waiting", "granted"):
            self.control.cancel(request["id"])
        record["claim"] = False
        record.pop("fence", None)
        self._save(record)

    def _unfinished(self, record):
        phase = record["phase"]
        if phase == "terminal":
            self._release(record)
        elif phase in ("arming", "reading") or (phase == "ui_required" and time.time() >= record["expires_at"]):
            self._terminal(record, "needs_review", "handoff_interrupted_or_expired", window_uncertain=True)
        return record

    def _prepare(self, record, operation_id, data, approval_token):
        try:
            fingerprint = digest(data)
        except (TypeError, ValueError, OverflowError, RecursionError) as exc:
            raise CadError("invalid_parameters", "В параметрах нужны конечные значения JSON.") from exc
        if record is not None:
            if record["fingerprint"] != fingerprint:
                raise CadError("idempotency_conflict", "Идентификатор уже связан с другими параметрами или документом.")
            self._unfinished(record)
            if record["phase"] == "terminal":
                return self._result(record)
        self.control.check(record.get("fence") if record else None)
        path, state = self._target(data["document_id"], data["path"])
        if record is None or record["phase"] != "ui_required":
            self._guard_window(self.workflow._address(path), state["descriptor"] if state else None,
                               data["document_id"])
        if record is None:
            # Help lookup and static panel checks may be expensive. Run them
            # before taking the live snapshot, not between observation and consent.
            card = self.catalog.query("describe", tool_id=data["tool_id"])
            if card["kind"] not in ("command", "application_command"):
                raise CadError("unsupported_context", "Карточка справки описывает раздел или панель.", {"card": card})
            contexts = set(card.get("contexts") or ())
            if state is not None and contexts and not contexts.intersection(CONTEXTS["drawing"]):
                raise CadError("unsupported_context", "Команда не сопоставлена с чертежом.", {"card": card})
            if data["expect"] is not None and state is None:
                raise CadError("unsupported_context", "Сопоставление объектов доступно для зарегистрированного CDW.")
            fields, expectation, unchecked = panel_plan(card, data["parameters"], data["expect"], state is not None)
        try:
            target, before, revision = self._observe(path, state, record["target"]["binding"] if record else None)
        except CadError as exc:
            if record is None or record["phase"] == "ui_required" or exc.code == "ui_target_inactive":
                raise
            self._cancel_approval(record)
            return self._terminal(record, "stale_revision", exc.code)
        if record is not None:
            if record["step"]["revision"] != revision or record["target"] != target:
                if record["phase"] == "ui_required":
                    raise CadError("ui_step_requires_resume", "Состояние изменилось после передачи. Завершите выданный шаг.")
                self._cancel_approval(record)
                return self._terminal(record, "stale_revision", "target_changed_since_approval_request", revision=revision)
            if record["phase"] == "ui_required":
                # Reads of large drawings can outlive a handoff, or the human
                # can pause while the STA is reading. Never replay a stale token.
                self._unfinished(record)
                if record["phase"] == "terminal":
                    return self._result(record)
                self.control.check(record["fence"])
                return {**self._result(record, handoff=True), "replayed": True}
        if data["expected_revision"] is not None and data["expected_revision"] != revision:
            raise CadError("stale_revision", "Текущая редакция отличается от ожидаемой.", {"revision": revision})
        if state is None and target["modified"] and target["change_stamp"] is None:
            raise CadError("scope_unobservable", "Для несохранённых правок нет независимой метки редакции.")
        if record is None:
            if contexts and not contexts.intersection(CONTEXTS[target["document_type"]]):
                raise CadError("unsupported_context", "Команда не сопоставлена с типом текущей вкладки.", {"card": card})
            expectation = _bind_existing(expectation, before, target["view"])
            record = {"id": operation_id, "input": data, "fingerprint": fingerprint, "phase": "approval_required",
                      "address": self.workflow._address(path), "target": target, "before": before,
                      "card": card, "expect": expectation, "unchecked_fields": unchecked}
            record["step"] = self._step(record, card, target, revision, fields)
            param_text = ", ".join(f"{encode(key)}={encode(value)}" for key, value in data["parameters"].items())
            action = ""
            if expectation:
                verb = {"added": "Создать", "changed": "Изменить", "removed": "Удалить"}[expectation["effect"]]
                ref = expectation.get("object_ref", "")
                action = f"{verb} {encode(expectation['native_type'])} {ref} (вид {target['view']}) · "
                if data["expect"]:
                    param_text += f" · проверка {encode(data['expect']['properties'])}"
            record["scope"] = {"document": path, "operation": f"{action}{card['title']} [{card['tool_id']}] · {param_text}",
                               "revision": revision, "kind": "ui",
                               "owner": digest([self.journal.owner, operation_id, data, target, revision])}
            self._save(record)
        if "request_id" not in record:
            request = self.control.request(**record["scope"])
            record["request_id"] = request["id"]
            self._save(record)
        else:
            request = self._approval(record)
        if approval_token is not None and (not request or request["id"] != approval_token):
            raise CadError("shared_scope_mismatch", "Разрешение панели относится к другому запросу.")
        if not request or request["state"] not in ("waiting", "granted"):
            return self._terminal(record, "approval_expired", "approval_no_longer_pending")
        if request["state"] == "waiting":
            return self._result(record, request=request)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        record.update(phase="arming", claim=True, token=token, token_hash=digest(token),
                      expires_at=time.time() + LIVE_SECONDS)
        self._save(record)
        try:
            record["fence"] = self.control.take(request["id"], **record["scope"])
            latest = self.workflow.backend.observe_ui_target(path, target["document_uid"], target["binding"])
            if latest != target:
                return self._terminal(record, "stale_revision", "target_changed_during_handoff")
            self.control.check(record["fence"])
        except CadError as exc:
            status = "stale_revision" if "fence" in record else "approval_expired"
            return self._terminal(record, status, exc.code)
        record["phase"] = "ui_required"
        record["step"]["expires_at"] = record["expires_at"]
        self._save(record)
        return self._result(record, handoff=True)

    def _complete(self, record, token, receipt, cancel):
        if (not token or not record.get("token") or record["phase"] != "ui_required"
                or not secrets.compare_digest(record["token"], token)):
            raise CadError("invalid_token", "Токен неизвестен или уже использован.")
        step = record["step"]
        if not cancel and (not isinstance(receipt, dict) or receipt.get("status") not in
                           ("completed", "cancelled", "ui_unavailable")):
            raise CadError("invalid_receipt", "Нужен отчёт completed, cancelled или ui_unavailable.")
        record["phase"] = "reading"
        record.pop("token")
        self._save(record)
        if cancel and receipt is None:
            return self._terminal(record, "needs_review", "active_cancel_without_handback", window_uncertain=True)
        if (not isinstance(receipt, dict) or any(key not in receipt or type(receipt[key]) is not type(step[key])
                                               or receipt[key] != step[key]
                                               for key in step["receipt_fields"] if key != "status")
                or (cancel and receipt.get("status") not in ("cancelled", "ui_unavailable"))):
            return self._terminal(record, "needs_review", "receipt_scope", window_uncertain=True)
        try:
            self.control.check(record["fence"])
            state = self.journal.load(step["document_id"]) if step["document_id"] else None
            target, after, revision = self._observe(step["path"], state, record["target"]["binding"])
            self.control.check(record["fence"])
        except CadError as exc:
            return self._terminal(record, "needs_review", exc.code, window_uncertain=True)
        if any(target[key] != record["target"][key] for key in _TARGET_KEYS):
            return self._terminal(record, "needs_review", "window_changed", window_uncertain=True)
        status, reason, readback = _readback(record, target, after, receipt)
        return self._terminal(record, status, reason, readback=readback, revision=revision)

    def command(self, action, *, tool_id=None, document_id=None, path=None, parameters=None, operation_id=None,
                resume_token=None, approval_token=None, receipt=None, expected_revision=None, expect=None):
        if action not in ("prepare", "complete", "cancel", "status"):
            raise CadError("invalid_action", "Допустимы prepare, complete, cancel и status.")
        if self.control is None or not callable(getattr(self.workflow.backend, "observe_ui_target", None)):
            raise CadError("ui_unavailable", "Для передачи команды нужен совместный режим с наблюдением окна Windows.")
        if resume_token is not None:
            nonempty(resume_token, "resume_token")
            if not resume_token.startswith(TOKEN_PREFIX) or not resume_token.isascii():
                raise CadError("invalid_token", "Это не токен команды каталога.")
        with self.journal.gate():
            self._table()
            if action == "prepare":
                operation_id = nonempty(operation_id, "operation_id") if operation_id is not None else uuid.uuid4().hex
                tool_id = nonempty(tool_id, "tool_id")
                if parameters is not None and not isinstance(parameters, dict):
                    raise CadError("invalid_parameters", "Параметры передаются объектом с именами полей.")
                if expect is not None and (not isinstance(expect, dict) or
                        set(expect) - {"object_ref"} != {"effect", "native_type", "properties"} or
                        expect["effect"] not in ("added", "removed", "changed") or
                        ("object_ref" in expect and (expect["effect"] == "added"
                         or not isinstance(expect["object_ref"], str) or not expect["object_ref"].strip())) or
                        not isinstance(expect["native_type"], str) or not expect["native_type"].strip() or
                        not isinstance(expect["properties"], dict) or "native_type" in expect["properties"]):
                    raise CadError("invalid_expectation", "Укажите effect, native_type и properties. "
                                   "Ссылка object_ref возможна при changed и removed.")
                data = {"tool_id": tool_id, "document_id": document_id, "path": path, "parameters": parameters or {},
                        "expected_revision": expected_revision, "expect": expect}
                return self._prepare(self._load(operation_id), operation_id, data, approval_token)
            if operation_id is not None:
                nonempty(operation_id, "operation_id")
            elif resume_token is None:
                raise CadError("invalid_argument", "Укажите operation_id или токен переданного шага.")
            record = self._load(token=resume_token) if resume_token else self._load(operation_id)
            if not record or (operation_id is not None and record["id"] != operation_id):
                raise CadError("invalid_token" if resume_token else "unknown_operation", "Шаг команды неизвестен.")
            if record["phase"] == "terminal" and action == "complete":
                raise CadError("invalid_token", "Этот шаг уже завершён.")
            self._unfinished(record)
            if action == "status" or record["phase"] == "terminal":
                return self._result(record, request=self._approval(record))
            if action == "cancel" and record["phase"] == "approval_required":
                self._cancel_approval(record)
                return self._terminal(record, "cancelled", "no_handoff")
            return self._complete(record, resume_token, receipt, action == "cancel")

    def resume(self, token, receipt):
        return self.command("complete", resume_token=token, receipt=receipt)
