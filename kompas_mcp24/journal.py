"""Crash-durable document state and append-only history for cooperating MCP processes."""

import json
import os
import sqlite3
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from .common import CadError


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def window_key(descriptor):
    """Separate broker connections can be addressing the very same physical KOMPAS window."""
    if descriptor["mode"] == "shared" and type(descriptor.get("pid")) is int:
        return f'kompas-window:{descriptor["pid"]}'
    return descriptor["instance"]


def same_address(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    mode, _, path = a.partition("|")
    other_mode, _, other_path = b.partition("|")
    if mode != other_mode:
        return False
    try:
        return os.path.samefile(path, other_path)
    except OSError:
        return False


def unresolved(state):
    return any((r.get("run") or r.get("recovery_origin")) and r.get("status") in ("unknown", "ambiguous", "stale_revision")
               for r in state["known"].values())


class Journal:
    def __init__(self, directory: Path, coordination=None):
        directory = Path(directory).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        shared = Path(coordination).resolve() if coordination is not None else directory
        shared.mkdir(parents=True, exist_ok=True)
        self.db = directory / "journal.sqlite3"
        self.locks = sorted({directory / "writer.sqlite3", shared / "writer.sqlite3"})
        self.claims = shared / "claims.sqlite3"
        self.owner = os.path.normcase(str(directory))
        with self.connection() as conn:
            begin = ""
            if not conn.execute("SELECT 1 FROM main.sqlite_master LIMIT 1").fetchone():
                # Only reserve both databases if coordination also needs DDL.
                # Competing installers cannot safely upgrade a shared read lock
                # after checking the existing parts of an incomplete schema.
                ready = conn.execute("""
                    SELECT count(*) FROM coordination.sqlite_master
                    WHERE (type='table' AND name IN ('claims', 'checkpoints'))
                       OR (type='index' AND name='checkpoint_manifest')
                """).fetchone()[0] == 3
                begin = "BEGIN DEFERRED;" if ready else "BEGIN IMMEDIATE;"
            conn.executescript(begin + """
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY, address TEXT NOT NULL, state TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS document_address ON documents(address);
                CREATE TABLE IF NOT EXISTS events (
                    sequence INTEGER PRIMARY KEY, doc TEXT NOT NULL,
                    occurred REAL NOT NULL, kind TEXT NOT NULL, detail TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_doc ON events(doc, sequence);
                CREATE TABLE IF NOT EXISTS tickets (hash TEXT PRIMARY KEY, doc TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS checkpoints (path TEXT PRIMARY KEY, record TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS coordination.claims (
                    owner TEXT NOT NULL, doc TEXT NOT NULL, address TEXT NOT NULL,
                    mode TEXT NOT NULL, instance TEXT NOT NULL, kind TEXT NOT NULL, expires REAL,
                    PRIMARY KEY(owner, doc)
                );
                CREATE TABLE IF NOT EXISTS coordination.checkpoints (
                    address TEXT PRIMARY KEY, manifest_digest TEXT NOT NULL, record TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS coordination.checkpoint_manifest ON checkpoints(manifest_digest);
            """)

    @contextmanager
    def gate(self):
        """Keep an OS-backed SQLite lock across commits, CAD calls and observations.

        A second database lets the intent commit (FULL sync) before the external action.
        Kernel lock release on client death makes the intent recoverable by the next process.
        """
        with ExitStack() as holders:
            for path in self.locks:
                gate = holders.enter_context(closing(sqlite3.connect(path, timeout=15)))
                try:
                    gate.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError as exc:
                    if getattr(exc, "sqlite_errorcode", None) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                        raise CadError("writer_busy", "Другой клиент удерживает блокировку записи.") from exc
                    raise
            yield

    @contextmanager
    def connection(self):
        with closing(sqlite3.connect(self.db, timeout=15)) as conn:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute("ATTACH DATABASE ? AS coordination", (str(self.claims),))
            conn.execute("PRAGMA coordination.synchronous=FULL")
            with conn:
                yield conn

    def guard_other_journals(self, mode, instance=None, address=None, *, edit_document=None):
        with self.connection() as conn:
            rows = conn.execute("""SELECT address,instance,kind,expires,owner,doc FROM coordination.claims
                                   WHERE mode=? AND (owner != ? OR kind IN ('ui_command','edit'))""",
                                (mode, self.owner)).fetchall()
        for location, window, kind, expires, owner, doc in rows:
            if kind == "edit":
                if owner == self.owner and doc == edit_document:
                    continue
                if window == instance or same_address(location, address):
                    raise CadError("recovery_required", "В исходном журнале нужно сверить незавершённую правку.")
            holds_window = kind == "ui_command" or (kind == "ui" and expires > time.time())
            if holds_window and (instance is None or window == instance):
                raise CadError("window_busy", "Завершите или сверьте текущую команду в этом окне КОМПАСа.")
            if same_address(location, address):
                raise CadError("recovery_required", "В исходном журнале нужно сверить незавершённую запись.")

    def guard_reopen(self, address, *, recovering=None):
        with self.connection() as conn:
            rows = conn.execute("SELECT doc,address,kind FROM coordination.claims WHERE owner=?", (self.owner,)).fetchall()
        for doc_id, path, kind in rows:
            if doc_id == recovering and kind in ("write", "edit"):
                continue
            if same_address(address, path):
                code = "window_busy" if kind == "ui" else "recovery_required"
                raise CadError(code, "Сначала сверьте состояние ранее открытой копии.", {"document_id": doc_id})

    def find(self, doc_id):
        with self.connection() as conn:
            row = conn.execute("SELECT state FROM documents WHERE id=?", (doc_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def load(self, doc_id):
        state = self.find(doc_id)
        if state is None:
            raise CadError("unknown_document", "Документ не зарегистрирован в этом журнале.")
        return state

    def at_address(self, address):
        with self.connection() as conn:
            row = conn.execute("SELECT state FROM documents WHERE address=? ORDER BY rowid DESC LIMIT 1",
                               (address,)).fetchone()
        return json.loads(row[0]) if row else None

    def other_pending(self, instance, doc_id):
        """Panel input is exclusive across documents attached to the same CAD instance."""
        with self.connection() as conn:
            rows = conn.execute("SELECT state FROM documents WHERE id != ?", (doc_id,)).fetchall()
        for row, in rows:
            state = json.loads(row)
            if window_key(state["descriptor"]) == instance and state.get("step"):
                yield state

    def active_steps(self, mode):
        with self.connection() as conn:
            rows = conn.execute("SELECT state FROM documents").fetchall()
        for row, in rows:
            state = json.loads(row)
            if state["descriptor"]["mode"] == mode and state.get("step"):
                yield state

    def save(self, state, kind, detail=None, *, ticket_hash=None, checkpoint=None):
        doc_id = state["id"]
        with self.connection() as conn:
            conn.execute("""INSERT INTO documents(id,address,state) VALUES (?,?,?)
                            ON CONFLICT(id) DO UPDATE SET state=excluded.state,address=excluded.address""",
                         (doc_id, state["address"], encode(state)))
            conn.execute("INSERT INTO events(doc,occurred,kind,detail) VALUES (?,?,?,?)",
                         (doc_id, time.time(), kind, encode(detail or {})))
            # With rollback journals, the document intent and the workspace claim are
            # committed in the same SQLite multi-database transaction.
            conn.execute("DELETE FROM coordination.claims WHERE owner=? AND doc=?", (self.owner, doc_id))
            if state.get("step") or state.get("intent") or state.get("edit_intent") or unresolved(state):
                step = state.get("step")
                claim = "ui" if step else ("edit" if state.get("edit_intent") else "write")
                conn.execute("INSERT INTO coordination.claims VALUES (?,?,?,?,?,?,?)",
                             (self.owner, doc_id, state["address"], state["descriptor"]["mode"],
                              window_key(state["descriptor"]), claim,
                              step["expires_at"] if step else None))
            if ticket_hash:
                conn.execute("INSERT INTO tickets(hash,doc) VALUES (?,?)", (ticket_hash, doc_id))
            if checkpoint:
                address, record = checkpoint
                conn.execute("INSERT OR REPLACE INTO checkpoints(path,record) VALUES (?,?)", (address, encode(record)))
                compact = {"sha256": record["sha256"], "policy": record["policy"],
                           "known": {}, "plans": {}, "latest_plan": None}
                if record.get("reserved_edit_keys"):
                    compact["reserved_edit_keys"] = record["reserved_edit_keys"]
                conn.execute("INSERT OR REPLACE INTO coordination.checkpoints VALUES (?,?,?)",
                             (address, record["manifest_sha256"], encode(compact)))

    def token_owner(self, token_hash):
        with self.connection() as conn:
            row = conn.execute("SELECT doc FROM tickets WHERE hash=?", (token_hash,)).fetchone()
        if not row:
            raise CadError("invalid_token", "Запрос продолжения неизвестен.")
        return row[0]

    def checkpoint_at(self, address):
        with self.connection() as conn:
            row = conn.execute("SELECT record FROM checkpoints WHERE path=?", (address,)).fetchone()
            if row is None:
                row = conn.execute("SELECT record FROM coordination.checkpoints WHERE address=?", (address,)).fetchone()
        return json.loads(row[0]) if row else None

    def checkpoint_by_manifest(self, checksum):
        with self.connection() as conn:
            row = conn.execute("SELECT record FROM coordination.checkpoints WHERE manifest_digest=?", (checksum,)).fetchone()
        return json.loads(row[0]) if row else None

    def history(self, doc_id):
        with self.connection() as conn:
            rows = conn.execute("SELECT sequence,occurred,kind,detail FROM events WHERE doc=? ORDER BY sequence",
                                (doc_id,)).fetchall()
        return [{"sequence": seq, "time": when, "event": kind, "detail": json.loads(detail)}
                for seq, when, kind, detail in rows]
