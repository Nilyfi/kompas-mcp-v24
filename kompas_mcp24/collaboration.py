"""Local human handoffs. Transactions never span CAD, UI work or journal calls."""

import json
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .common import CadError, digest


REQUEST_SECONDS = 300
GRANT_SECONDS = 60
ACTIVE_SECONDS = 330
ACTIVITY_SECONDS = 90

_ERRORS = {
    "shared_paused": "Человек включил паузу. Продолжить можно через панель совместной работы.",
    "shared_handoff_required": "Ожидается согласие человека в панели. После передачи повторите исходный вызов.",
    "shared_busy": "Предыдущая передача ещё действует. Проверьте файл и операцию в панели.",
    "shared_stale": "Передача недействительна или её исход неизвестен. Проверьте текущее состояние в панели.",
    "shared_scope_mismatch": "Вид передачи, файл, операция, редакция или инициатор расходятся с запросом.",
}


def _phase(request, now):
    phase = request["state"]
    if request["expires_at"] is not None and now >= request["expires_at"]:
        if phase in ("waiting", "granted"):
            return "expired"
        if phase in ("active", "stopping"):
            return "stale"
    return phase


def _public(request, now):
    if not request:
        return None
    return {**{key: value for key, value in request.items() if key not in ("fence", "edit_client")},
            "state": _phase(request, now)}


def _refuse(code, request, now):
    visible = _public(request, now)
    details = {"request_id": visible["id"], "request": visible} if visible else {}
    raise CadError(code, _ERRORS[code], details)


def _current(data, request_id, now):
    request = data["request"]
    if not request or request["id"] != request_id:
        _refuse("shared_stale", request, now)
    return request


def _check_pause(data, now):
    if data["paused"]:
        _refuse("shared_paused", data["request"], now)


def _set_final(request, state, now):
    request.update(state=state, fence=None, expires_at=None, updated_at=now)


def _stop_request(request, now):
    phase = _phase(request, now)
    if phase in ("waiting", "granted"):
        _set_final(request, "cancelled", now)
    elif phase == "active":
        request.update(state="stopping", updated_at=now)


def _drop_edit_session(data, now):
    grant = data.pop("edit_session", None)
    request = data["request"]
    if grant and request and request.get("edit_session_id") == grant["id"]:
        _stop_request(request, now)


def _panel_target(data, now):
    request = data["request"]
    if (request and request.get("edit_client")
            and _phase(request, now) in ("waiting", "granted", "active", "stopping")):
        return {"document": request["document"], "client": request["edit_client"], "target_id": request["target_id"]}
    return data.get("edit_target")


def _visible_access(record):
    return {k: v for k, v in record.items() if k != "client"} if record else None


def _scope(document, operation, revision, kind, owner):
    if kind not in ("edit", "ui"):
        raise CadError("invalid_input", "Выберите передачу правки (edit) или управления окном (ui).")
    scope = dict(document=str(document) if isinstance(document, Path) else document,
                 operation=operation, revision=revision, kind=kind, owner=owner)
    if any(not isinstance(value, str) or not value.strip() for value in scope.values()):
        raise CadError("invalid_input", "Для передачи нужны файл, операция, редакция и инициатор.")
    return scope


def _status(data, now):
    request = _public(data["request"], now)
    activity = data["activity"]
    window_owner = "unknown"
    if request:
        display = request
        state = request["state"]
        window_owner = "human"
        if request["kind"] == "ui":
            window_owner = {"granted": "reserved", "active": "assistant", "stopping": "returning",
                            "uncertain": "unknown", "stale": "unknown"}.get(state, "human")
    elif activity:
        display = activity
        state = "reported" if now < activity["updated_at"] + ACTIVITY_SECONDS else "stale"
        if state == "reported":
            window_owner = "human"
    elif data.get("edit_target"):
        display, state, window_owner = data["edit_target"], "attached", "human"
    else:
        display, state = {}, "unknown"
    if data["paused"] and state not in ("stopping", "stale", "uncertain"):
        state = "paused"
    return dict(paused=data["paused"], state=state, window_owner=window_owner,
                document=display.get("document"), operation=display.get("operation"),
                request=request, activity=activity, edit_target=_visible_access(_panel_target(data, now)),
                edit_session=_visible_access(data.get("edit_session")))


class SharedControl:
    """One handoff at a time in a shared state directory. The fence is private to its taker."""

    def __init__(self, state_dir, *, clock=time.time):
        self.db = Path(state_dir).expanduser().resolve() / "collaboration.sqlite3"
        self.clock = clock
        self.client_id = uuid.uuid4().hex
        try:
            self.db.parent.mkdir(parents=True, exist_ok=True)
            with self._connection() as conn, conn:
                conn.execute("CREATE TABLE IF NOT EXISTS control (id INTEGER PRIMARY KEY CHECK(id=1), data TEXT NOT NULL)")
                conn.execute("INSERT OR IGNORE INTO control VALUES (1, ?)",
                             (json.dumps(dict(paused=False, activity=None, request=None)),))
        except OSError as exc:
            raise CadError("shared_control_unavailable", "Не удалось открыть каталог панели.") from exc

    @contextmanager
    def _connection(self):
        try:
            with closing(sqlite3.connect(self.db, timeout=2)) as conn:
                yield conn
        except sqlite3.Error as exc:
            raise CadError("shared_control_unavailable", "База панели недоступна. Состояние окна неизвестно.") from exc

    @contextmanager
    def _transaction(self, *, write=False):
        with self._connection() as conn, conn:
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            row = conn.execute("SELECT data FROM control WHERE id=1").fetchone()
            try:
                data = json.loads(row[0])
                if not isinstance(data["paused"], bool) or not {"request", "activity"} <= data.keys():
                    raise ValueError
            except (IndexError, KeyError, TypeError, ValueError) as exc:
                raise CadError("shared_control_unavailable", "Запись панели повреждена. Состояние окна неизвестно.") from exc
            yield data, self.clock()
            if write:
                conn.execute("UPDATE control SET data=? WHERE id=1",
                             (json.dumps(data, ensure_ascii=False, allow_nan=False),))

    def status(self):
        with self._transaction() as (data, now):
            return _status(data, now)

    def _target(self, document, document_id):
        if not isinstance(document_id, str) or not document_id.strip():
            raise CadError("invalid_argument", "Нужен идентификатор присоединённого чертежа.")
        # A document_id is minted for a verified native attachment. A new server
        # cannot reuse an approval even if it shares the old SQLite directory.
        return {"document": str(document), "client": self.client_id,
                "target_id": digest([self.client_id, document_id, str(document)])}

    def offer_edit_target(self, document, document_id):
        target = self._target(document, document_id)
        with self._transaction(write=True) as (data, now):
            request = data["request"]
            if (request and request.get("edit_client") == self.client_id and request["document"] == target["document"]
                    and request["target_id"] != target["target_id"]):
                _stop_request(request, now)
            grant = data.get("edit_session")
            if (grant and grant["client"] == self.client_id and grant["document"] == target["document"]
                    and grant["target_id"] != target["target_id"]):
                _drop_edit_session(data, now)
                grant = None
            data["edit_target"] = target
            return {"target_id": target["target_id"], "allowed": bool(grant and grant["target_id"] == target["target_id"])}

    def grant_session(self, target_id):
        """Owner action for the attachment displayed in the panel. Does not grant UI access."""
        with self._transaction(write=True) as (data, now):
            _check_pause(data, now)
            target, request = _panel_target(data, now), data["request"]
            if not target or target["target_id"] != target_id:
                _refuse("shared_stale", request, now)
            if request and _phase(request, now) in ("stale", "uncertain", "stopping"):
                _refuse("shared_stale", request, now)
            grant = data.get("edit_session")
            if not grant or grant["target_id"] != target_id:
                _drop_edit_session(data, now)
                grant = data["edit_session"] = {**target, "id": uuid.uuid4().hex}
            if request and request.get("target_id") == target_id and request["kind"] == "edit":
                phase = _phase(request, now)
                if phase in ("waiting", "granted", "active"):
                    request["edit_session_id"] = grant["id"]
                if phase == "waiting":
                    request.update(state="granted", updated_at=now, expires_at=now + GRANT_SECONDS)
            return _status(data, now)

    def revoke_session(self, grant_id):
        with self._transaction(write=True) as (data, now):
            grant = data.get("edit_session")
            if not grant or grant["id"] != grant_id:
                _refuse("shared_stale", data["request"], now)
            _drop_edit_session(data, now)
            return _status(data, now)

    def end_session(self, document=None, document_id=None):
        """Forget this client's attachment only. Other connected clients keep their own state."""
        target_id = self._target(document, document_id)["target_id"] if document_id is not None else None
        with self._transaction(write=True) as (data, now):
            request = data["request"]
            if (request and request.get("edit_client") == self.client_id
                    and (target_id is None or request["target_id"] == target_id)):
                _stop_request(request, now)
            for key in ("edit_target", "edit_session"):
                record = data.get(key)
                if record and record["client"] == self.client_id and (target_id is None or record["target_id"] == target_id):
                    if key == "edit_session":
                        _drop_edit_session(data, now)
                    else:
                        data.pop(key)

    def publish(self, *, document, operation, state, owner):
        """Report background work. A report can never take or release the window."""
        with self._transaction(write=True) as (data, now):
            data["activity"] = dict(document=str(document), operation=operation, state=state,
                                    owner=owner, updated_at=now)
            request = data["request"]
            if request and _phase(request, now) in ("expired", "finished", "released", "cancelled"):
                data["request"] = None
            return _status(data, now)

    def pause(self):
        with self._transaction(write=True) as (data, now):
            data["paused"] = True
            request = data["request"]
            if request:
                phase = _phase(request, now)
                if phase in ("waiting", "granted"):
                    _set_final(request, "cancelled", now)
                elif phase == "active":
                    request.update(state="stopping", updated_at=now)
            return _status(data, now)

    def resume(self):
        with self._transaction(write=True) as (data, now):
            data["paused"] = False
            return _status(data, now)

    def check(self, fence=None):
        """At an operation boundary, verify pause and (for a handed-off command) ownership."""
        with self._transaction() as (data, now):
            _check_pause(data, now)
            if fence is not None:
                request = data["request"]
                if not (request and request["fence"] == fence and _phase(request, now) == "active"):
                    _refuse("shared_stale", request, now)

    def request(self, *, document, operation, revision, kind, owner, document_id=None):
        scope = _scope(document, operation, revision, kind, owner)
        target = self._target(document, document_id) if kind == "edit" and document_id is not None else None
        if target:
            scope["target_id"] = target["target_id"]
        with self._transaction(write=True) as (data, now):
            _check_pause(data, now)
            previous = data["request"]
            if previous:
                phase = _phase(previous, now)
                if phase in ("stale", "uncertain", "stopping"):
                    _refuse("shared_stale", previous, now)
                if phase in ("waiting", "granted", "active"):
                    same_target = previous.get("target_id") == scope.get("target_id")
                    if same_target and all(previous.get(key) == value for key, value in scope.items()):
                        return _public(previous, now)
                    _refuse("shared_busy", previous, now)
            request = {**scope, "id": uuid.uuid4().hex, "state": "waiting", "fence": None,
                       "updated_at": now, "expires_at": now + REQUEST_SECONDS}
            if target:
                data["edit_target"] = target
                request["edit_client"] = self.client_id
                grant = data.get("edit_session")
                if grant and grant["target_id"] == target["target_id"]:
                    request.update(state="granted", edit_session_id=grant["id"], expires_at=now + GRANT_SECONDS)
            data["request"] = request
            return _public(request, now)

    def grant(self, request_id, kind):
        """The human approves the ID and transfer type actually displayed on the panel."""
        with self._transaction(write=True) as (data, now):
            _check_pause(data, now)
            request = _current(data, request_id, now)
            if kind != request["kind"]:
                _refuse("shared_scope_mismatch", request, now)
            phase = _phase(request, now)
            if phase == "waiting":
                request.update(state="granted", updated_at=now, expires_at=now + GRANT_SECONDS)
            elif phase != "granted":
                _refuse("shared_stale", request, now)
            return _public(request, now)

    def take(self, request_id, *, document, operation, revision, kind, owner, document_id=None):
        scope = _scope(document, operation, revision, kind, owner)
        target_id = self._target(document, document_id)["target_id"] if kind == "edit" and document_id is not None else None
        with self._transaction(write=True) as (data, now):
            _check_pause(data, now)
            request = _current(data, request_id, now)
            if any(request[key] != value for key, value in scope.items()) or request.get("target_id") != target_id:
                _refuse("shared_scope_mismatch", request, now)
            phase = _phase(request, now)
            if phase != "granted":
                code = {"waiting": "shared_handoff_required", "active": "shared_busy"}.get(phase, "shared_stale")
                _refuse(code, request, now)
            fence = uuid.uuid4().hex
            request.update(state="active", fence=fence, updated_at=now, expires_at=now + ACTIVE_SECONDS)
            return fence

    def finish(self, fence, *, uncertain=False):
        """A late completion can only change its own slot. Unknown outcomes need human release."""
        with self._transaction(write=True) as (data, now):
            request = data["request"]
            if not (request and request["state"] in ("active", "stopping") and request["fence"] == fence):
                return False
            _set_final(request, "uncertain" if uncertain else "finished", now)
            if uncertain and request.get("edit_session_id") == (data.get("edit_session") or {}).get("id"):
                _drop_edit_session(data, now)
            return True

    def cancel(self, request_id):
        """Withdraw exactly this unstarted request, including a grant nobody has taken."""
        with self._transaction(write=True) as (data, now):
            request = data["request"]
            if not (request and request["id"] == request_id and _phase(request, now) in ("waiting", "granted")):
                return False
            _set_final(request, "cancelled", now)
            return True

    def invalidate(self, document, *, revision):
        with self._transaction(write=True) as (data, now):
            request = data["request"]
            if not (request and request["document"] == str(document) and request["revision"] != revision
                    and _phase(request, now) in ("waiting", "granted")):
                return False
            _set_final(request, "cancelled", now)
            return True

    def release(self, request_id):
        """Human withdrawal or confirmation that an interrupted participant really stopped."""
        with self._transaction(write=True) as (data, now):
            request = _current(data, request_id, now)
            phase = _phase(request, now)
            if phase in ("active", "stopping"):
                _refuse("shared_busy", request, now)
            if phase not in ("waiting", "granted", "expired", "stale", "uncertain"):
                _refuse("shared_stale", request, now)
            if phase in ("stale", "uncertain") and request.get("edit_session_id") == (data.get("edit_session") or {}).get("id"):
                _drop_edit_session(data, now)
            _set_final(request, "released", now)
            return _status(data, now)
