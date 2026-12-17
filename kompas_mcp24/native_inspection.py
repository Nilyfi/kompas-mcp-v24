"""Explicit inspection of one saved snapshot through an already-running v24.

IDocuments.Open(PathName, Visible=False, ReadOnly=True) is documented at
https://help.ascon.ru/KOMPAS_SDK/24/ru-RU/idocuments_open.html. The owner
document is never activated, saved, closed or passed to the drawing reader.
"""
from __future__ import annotations

import hashlib
import sys
import uuid
from pathlib import Path

from . import native_drawing as drawing
from .common import CadError
from .native import (NativeBackend, NativeSession, catalog, checked_version, configure_views,
                     logical_metadata, open_source)
from .native_windows import WindowsDesktop, api7_cast


def busy(reason, **details):
    return CadError("kompas_busy", "Безопасное чтение в текущем сеансе КОМПАСа недоступно.",
                    {"reason": reason, **details})


class InspectionPort:
    @classmethod
    def start(cls, **options):
        if sys.platform != "win32":
            raise CadError("windows_required", "Для чтения сохранённого CDW требуется Windows.")
        try:
            desk = WindowsDesktop()
            import win32gui
        except ImportError as exc:
            raise CadError("com_unavailable", "Для чтения из КОМПАСа требуется pywin32.") from exc
        com = desk.pythoncom
        com.CoInitializeEx(com.COINIT_APARTMENTTHREADED)
        try:
            return cls.bind(desk, win32gui, **options)
        except BaseException:
            com.CoUninitialize()
            raise

    @classmethod
    def bind(cls, desk, gui):
        pids = desk.pids()
        if len(pids) != 1:
            raise busy("В своём сеансе Windows нужен ровно один уже работающий КОМПАС.")
        # Looking in the ROT cannot start a new COM server.
        try:
            active = desk.com.GetActiveObject("KOMPAS.Application.7")
        except desk.pythoncom.com_error as exc:
            if exc.hresult != -2147221021:  # MK_E_UNAVAILABLE
                raise
            active = desk.com.GetActiveObject("KOMPAS.Application.5").ksGetApplication7
        port = cls()
        port.app = desk.com.gencache.EnsureDispatch(active)
        port.desktop, port.gui, port.pid = desk, gui, next(iter(pids))
        port.verify()
        return port

    def verify(self):
        if self.desktop.pids() != {self.pid} or self.desktop.window_pid(self.app) != self.pid:
            raise busy("Интерфейс не соответствует единственному окну КОМПАСа в этом сеансе.")
        if not self.gui.IsWindowEnabled(int(self.app.MainWindowHandle)):
            raise busy("Главное окно занято модальным действием.")

    def foreground(self):
        return int(self.gui.GetForegroundWindow() or 0)

    def cast(self, value, interface):
        return api7_cast(self.desktop, value, interface)

    def pump(self):
        self.desktop.pythoncom.PumpWaitingMessages()

    def close(self):
        self.app = None
        self.desktop.pythoncom.CoUninitialize()


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def identity(doc):
    if doc is None:
        return None
    pathname = doc.PathName
    # Unsaved drawings may have an empty path or just a default display name.
    return drawing.reference(doc), str(Path(pathname).resolve()).casefold() if pathname else ""


class InspectionSession:
    def __init__(self, workspace, port):
        self.workspace = workspace
        self.port = port
        self.docs = {}
        self.version = checked_version(port.app)
        self.instance = f"kompas24-inspect:{port.pid}:{uuid.uuid4().hex}"

    def focus(self):
        self.port.verify()
        return identity(self.port.app.ActiveDocument), self.port.foreground()

    def open_documents(self):
        docs = self.port.app.Documents
        return {identity(docs.Item(i)) for i in range(int(docs.Count))}

    def close_copy(self, state):
        # Only our newly returned, still invisible, clean and read-only document.
        if state.get("borrowed"):
            return False
        doc = state["doc"]
        expected = (state["ref"], str(state["path"]).casefold())
        self.port.verify()
        if (identity(doc) == expected and expected in self.open_documents() and not doc.Visible
                and bool(doc.ReadOnly) and not doc.Changed):
            if not doc.Close(0):
                raise busy("КОМПАС не подтвердил закрытие своей невидимой копии.")
            self.docs.pop(state["uid"], None)
            return True
        return False

    def check(self, state):
        if state.get("borrowed"):
            self.check_saved_revision(state)
            return
        after = self.focus()
        if after != state["focus"]:
            changed_document = after[0] != state["focus"][0]
            changed_foreground = after[1] != state["focus"][1]
            self.close_copy(state)
            raise busy("Изменилось состояние активного документа или переднего окна.",
                       active_document_changed=changed_document, foreground_changed=changed_foreground)
        expected = (state["ref"], str(state["path"]).casefold())
        doc = state["doc"]
        if (expected not in self.open_documents() or identity(doc) != expected or doc.Visible
                or not doc.ReadOnly or doc.Changed or int(doc.DocumentType) != 1):
            raise busy("Невидимость, неизменность, тип или принадлежность копии не подтверждены.")
        if state["path"].stat().st_nlink != 1 or file_hash(state["path"]) != state["sha256"]:
            self.close_copy(state)
            raise CadError("snapshot_changed", "Содержимое сохранённой копии изменилось.")

    def check_saved_revision(self, state):
        self.port.verify()
        source, snapshot, doc = state["observed_path"], state["path"], state["doc"]
        target = (state["ref"], str(source).casefold())
        documents = self.open_documents()
        matches = [key for key in documents if key and key[1] == target[1]]
        if matches != [target] or identity(doc) != target or int(doc.DocumentType) != 1:
            raise busy("Путь и ссылка не определяют единственный ранее открытый чертёж.")
        if doc.Changed:
            raise CadError("source_modified", "У открытого чертежа есть несохранённые изменения.")
        if (snapshot.stat().st_nlink != 1 or source.samefile(snapshot)
                or file_hash(snapshot) != state["sha256"] or file_hash(source) != state["sha256"]):
            raise CadError("snapshot_changed", "SHA-256 сохранённой копии и открытого исходника расходятся.")
        if doc.Changed or identity(doc) != target:
            raise CadError("source_modified", "Редакция открытого чертежа изменилась во время сверки SHA-256.")

    def inspect_saved_revision(self, path, source_name, metadata):
        if not isinstance(source_name, str):
            raise CadError("invalid_path", "Нужен явный абсолютный путь открытого исходного CDW.")
        source = Path(source_name)
        if (not source.is_absolute() or source.suffix.casefold() != ".cdw" or
                any(":" in part for part in source.parts[1:])):
            raise CadError("invalid_path", "Нужен явный абсолютный путь открытого исходного CDW.")
        source = source.resolve(strict=True)
        if not source.is_file() or source.samefile(path):
            raise CadError("snapshot_required", "Сохранённая копия и исходный CDW должны быть разными файлами.")
        self.port.verify()
        docs = self.port.app.Documents
        matches = []
        for i in range(int(docs.Count)):
            candidate = docs.Item(i)
            if identity(candidate)[1] == str(source).casefold():
                matches.append(candidate)
        if len(matches) != 1:
            raise busy("По явному пути должен быть открыт ровно один документ.")
        doc = matches[0]
        uid = uuid.uuid4().hex
        sha = file_hash(path)
        state = {"uid": uid, "borrowed": True, "ref": drawing.reference(doc), "doc": doc,
                 "observed_path": source, "path": path, "sha256": sha}
        self.check_saved_revision(state)
        state["aliases"] = configure_views(self.port, doc, metadata, create=False)
        _, views, _ = catalog(self.port, doc, state["aliases"])
        descriptor = {"path":str(path), "observed_path":str(source), "snapshot_file_sha256":sha,
                      "source":"kompas_open_document_api7", "disk_sha256_matches_snapshot":True,
                      "binding_to_saved_bytes":"not_proven",
                      "read_mode":"existing_saved_revision", "mode":"inspect", "read_only":True,
                      "instance":self.instance, "document_uid":uid, "pid":self.port.pid,
                      "version":self.version, "views":views}
        self.check_saved_revision(state)
        state["descriptor"] = logical_metadata(descriptor, metadata)
        self.docs[uid] = state
        return descriptor

    def open_document(self, name, create, metadata):
        if create:
            raise CadError("read_only", "Этот режим предназначен для чтения выбранной копии.")
        path = open_source(self.workspace, name, False)
        if path.stat().st_nlink != 1:
            raise CadError("snapshot_required", "Для чтения нужна отдельная копия без других жёстких ссылок.")
        if "read_existing_saved" in metadata:
            return self.inspect_saved_revision(path, metadata["read_existing_saved"], metadata)
        before = self.focus()
        known = self.open_documents()
        for state in self.docs.values():
            if not state.get("borrowed") and state["path"] == path:
                self.check(state)
                return logical_metadata(state["descriptor"], metadata)
        if any(item and item[1] == str(path).casefold() for item in known):
            raise CadError("snapshot_already_open", "Выбранный путь уже открыт другим участником сеанса.")
        if known or before[0] is not None:
            # IsWindowEnabled only excludes modal dialogs. An enabled owner
            # window can be in a drawing command; opening any document can end it.
            raise busy("В КОМПАСе открыты документы. Для чтения сохранённой редакции используйте read_existing_saved.",
                       reason_code="open_documents")
        sha = file_hash(path)
        if self.focus() != before or self.open_documents() != known:
            raise busy("Перед открытием изменилось состояние приложения.")
        doc = self.port.app.Documents.Open(str(path), False, True)
        if doc is None:
            raise busy("КОМПАС не открыл невидимую копию только для чтения.")
        actual = identity(doc)
        if not actual or actual[0] in {item[0] for item in known if item} or actual[1] != str(path).casefold():
            raise busy("Возвращённый документ нельзя однозначно отнести к выбранной копии.")
        uid = uuid.uuid4().hex
        state = {"uid": uid, "doc": doc, "ref": actual[0], "path": path, "sha256": sha, "focus": before}
        self.docs[uid] = state
        try:
            self.check(state)
            if self.open_documents() != known | {actual}:
                raise busy("Одновременно изменился состав других документов.")
            aliases = configure_views(self.port, doc, metadata, create=False)
            _, views, _ = catalog(self.port, doc, aliases)
            descriptor = {"path": str(path), "sha256": sha, "mode": "inspect", "instance": self.instance,
                          "document_uid": uid, "views": views, "version": self.version, "pid": self.port.pid,
                          "visible": False, "read_only": True}
            state.update(aliases=aliases, descriptor=logical_metadata(descriptor, metadata))
            self.check(state)
            return descriptor
        except BaseException:
            if uid in self.docs:
                self.close_copy(state)
            raise

    def managed(self, descriptor):
        state = self.docs.get(descriptor.get("document_uid"))
        file_sha = descriptor.get("snapshot_file_sha256", descriptor.get("sha256"))
        if (state is None or descriptor.get("instance") != self.instance
                or file_sha != state["sha256"] or descriptor.get("path") != str(state["path"])):
            raise CadError("stale_document", "Запрошенной сохранённой копии нет в сеансе чтения.")
        self.check(state)
        return state

    def snapshot(self, descriptor):
        state = self.managed(descriptor)
        result = NativeSession.read_held(self, state, descriptor, read_only=True)
        result.pop("active_document", None)
        if state.get("borrowed"):
            result.update(source="kompas_open_document_api7", disk_sha256_matches_snapshot=True,
                          binding_to_saved_bytes="not_proven", snapshot_file_sha256=state["sha256"])
        else:
            result.update(source="kompas_api7_read_only", sha256=state["sha256"])
        self.check(state)
        return result

    read_bounds = NativeSession.read_bounds

    def close(self):
        # Never issue a quit, save, activation or close of a pre-existing document.
        for state in tuple(self.docs.values()):
            if state.get("borrowed"):
                continue
            try:
                self.close_copy(state)
            except Exception:
                # A disconnected/busy server or changed ownership cannot be
                # cleaned up by safely issuing a different CAD command.
                continue


class InspectionBackend(NativeBackend):
    mode = "inspect"

    def __init__(self, workspace: Path):
        super().__init__(workspace, trial=True)

    def _new_session(self):
        port = InspectionPort.start()
        try:
            return InspectionSession(self.workspace.resolve(), port)
        except BaseException:
            port.close()
            raise

    def capabilities(self):
        source = drawing.capabilities()
        return {kind: {"status": "documented", "writers": [],
                       "readers": {field: ["api"] for field, channels in spec["readers"].items() if "api" in channels}}
                for kind, spec in source.items()}

    def open_document(self, path, create, metadata):
        if create or not path:
            raise CadError("read_only", "Явно укажите существующую сохранённую копию CDW.")
        return super().open_document(path, False, metadata)

    def create(self, doc, op, bindings):
        raise CadError("read_only", "Режим инспекции допускает только чтение.")

    def checkpoint(self, doc, destination):
        raise CadError("read_only", "Режим инспекции допускает только чтение.")

    def render_region(self, doc, region):
        raise CadError("preview_unavailable", "В режиме инспекции растр активного документа не запрашивается.")
