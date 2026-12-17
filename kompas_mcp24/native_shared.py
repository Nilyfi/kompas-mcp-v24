"""Document-addressed API7 editing in the owner's Windows session."""
from __future__ import annotations

import tempfile
import uuid
from pathlib import Path

from . import native_drawing as drawing
from .common import CadError, digest
from .native import (NativeBackend, NativeSession, atomic_copy_new, catalog, cdw_path,
                     checked_version, configure_views, logical_metadata, native_change_stamp, native_sheets, open_source)
from .native_inspection import InspectionPort, file_hash
from .native_windows import WindowsPort
from .planning import plan_sheet


class SharedPort(InspectionPort):
    child = None

    @classmethod
    def bind(cls, desk, gui, *, allow_launch, private=False):
        if desk.pids():
            if private:
                raise CadError("kompas_busy", "Уже запущен КОМПАС. Подключение к чужому процессу запрещено.")
            return super().bind(desk, gui)
        if not allow_launch:
            raise CadError("kompas_busy", "Для присоединения откройте выбранный чертёж в КОМПАС-3D v24.")
        # WindowsPort claims only a freshly launched PID, its ROT interface and an empty app.
        owned = WindowsPort.claim(desk)
        port = cls()
        port.app, port.child, port.pid = owned.app, owned.child, owned.pid
        port.desktop, port.gui = desk, gui
        try:
            port.verify()
        except BaseException:
            port.quit_private_if_empty()
            desk.api5 = None
            raise
        return port

    def quit_private_if_empty(self):
        if self.child is None:
            return False
        try:
            self.verify()
            app = self.app
            if (drawing.sdk_flag(app.Visible) or app.ActiveDocument is not None
                    or app.Documents.Count != 0):
                return False
            self.verify()
            if drawing.sdk_flag(app.Visible) or app.ActiveDocument is not None or app.Documents.Count != 0:
                return False
            app.Quit()
            return True
        except Exception:
            return False  # Never terminate a process when ownership or idle state is uncertain.

    def verify(self):
        if self.child is not None and self.child.poll() is not None:
            raise CadError("stale_document", "Запущенный мостом экземпляр КОМПАСа завершён.")
        super().verify()

    def persist_file(self, doc):
        com = self.desktop.pythoncom
        try:
            return doc._oleobj_.QueryInterface(com.IID_IPersistFile)
        except com.com_error as exc:
            if exc.hresult == -2147467262:  # E_NOINTERFACE
                return None
            raise

    def close(self):
        self.desktop.api5 = None  # set by WindowsDesktop.bind_child only on the launch route
        super().close()


def document_path(doc):
    name = doc.PathName
    if name and Path(name).is_absolute():
        return Path(name).resolve()
    return None


def file_state(path):
    try:
        stat = path.stat()
    except OSError:
        raise CadError("stale_document", "Файл открытого чертежа недоступен.") from None
    if stat.st_nlink != 1 or not path.is_file() or not stat.st_size:
        raise CadError("stale_document", "Нужен непустой отдельный файл чертежа без жёстких ссылок.")
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


class SharedSession:
    def __init__(self, workspace, port):
        self.port, self.workspace = port, workspace
        port.verify()
        self.version = checked_version(port.app)
        self.instance = f"kompas24-shared:{port.pid}:{uuid.uuid4().hex}"
        self.docs = {}

    def listed(self):
        docs = self.port.app.Documents
        return [docs.Item(i) for i in range(int(docs.Count))]

    def require_idle(self, doc):
        if doc is None:
            return
        try:
            busy = drawing.sdk_flag(self.port.cast(doc, "IKompasDocument1").IsActiveProcessRunning)
        except Exception:
            raise CadError("kompas_busy", "Не удалось проверить состояние команды в документе.") from None
        if busy:
            raise CadError("kompas_busy", "Дождитесь завершения текущей команды в документе.")

    def focus(self):
        self.port.verify()
        # In v24 Add/Open(False) changes IApplication.ActiveDocument even while the
        # user's document frame remains active. IDocumentFrame.Active is the UI tab.
        active, hwnd = None, None
        for doc in self.listed():
            if not drawing.sdk_flag(doc.Visible):
                continue
            frames = doc.DocumentFrames
            for index in range(int(frames.Count)):
                frame = frames.Item(index)
                if drawing.sdk_flag(frame.Active):
                    if active is not None:
                        raise CadError("focus_unconfirmed", "Одновременно обнаружено несколько активных окон документа.")
                    active, hwnd = doc, int(frame.GetHWND())
                    if not hwnd:
                        raise CadError("focus_unconfirmed", "Не прочитан дескриптор активного окна документа.")
        view = None
        if active is not None and int(active.DocumentType) in (1, 2):  # drawing, fragment
            view = self.port.cast(active, "IKompasDocument2D").ViewsAndLayersManager.Views.ActiveView
        return active, view, hwnd, self.port.foreground()

    def still_focused(self, before):
        if self.focus() != before:
            raise CadError("focus_changed", "При открытии копии изменились активное окно, документ или вид.")

    def validate(self, state, *, check_disk=True):
        self.port.verify()
        doc, path, ref = state["doc"], state["path"], state["ref"]
        matches = [item for item in self.listed()
                   if drawing.reference(item) == ref or document_path(item) == path]
        # pywin32 compares the underlying COM identities. A reused ref/path after closing
        # and reopening a tab must not transfer the old descriptor to the new document.
        if (len(matches) != 1 or matches[0] != doc or drawing.reference(doc) != ref
                or document_path(doc) != path or cdw_path(self.workspace, path) != path
                or int(doc.DocumentType) != 1):
            raise CadError("stale_document", "Изменились путь, ссылка или экземпляр открытого чертежа.")
        stamp = file_state(path)
        if not state["shared"]:
            if drawing.sdk_flag(doc.Visible):
                raise CadError("ownership_changed", "Рабочая копия стала видимой в пользовательском сеансе.")
            if check_disk and stamp != state["disk"]:
                raise CadError("stale_document", "Рабочий файл на диске изменён вне проверенного сохранения.")
        return stamp

    def managed(self, descriptor):
        state = self.docs.get(descriptor.get("document_uid"))
        if (state is None or descriptor.get("instance") != self.instance or descriptor.get("mode") != "shared"
                or descriptor.get("path") != str(state["path"])
                or descriptor.get("shared_document") is not state["shared"]):
            raise CadError("stale_document", "Описатель не относится к выбранному открытому CDW.")
        self.validate(state)
        return state

    def view_context(self, state):
        collection, metadata, handles = catalog(self.port, state["doc"], state["aliases"])
        if not state["shared"]:
            return metadata, handles, None  # a private hidden document needs no window current view
        active = collection.ActiveView
        if active is None or not any(active == view for view in handles.values()):
            raise CadError("view_identity", "Не подтверждён текущий вид выбранного чертежа.")
        return metadata, handles, active

    def register(self, doc, path, source, metadata, *, create, shared):
        uid = uuid.uuid4().hex
        state = {"doc":doc, "ref":drawing.reference(doc), "path":path, "shared":shared,
                 "disk":file_state(path), "aliases":{}}
        self.validate(state)
        state["aliases"] = configure_views(self.port, doc, metadata, create)
        state["views"] = self.view_context(state)
        descriptor = {"path":str(path), "mode":"shared", "instance":self.instance, "document_uid":uid,
                      "views":state["views"][0], "version":self.version, "pid":self.port.pid,
                      "source_path":str(source) if source is not None else None, "shared_document":shared,
                      "visible":drawing.sdk_flag(doc.Visible), "read_only":drawing.sdk_flag(doc.ReadOnly),
                      "sheets":native_sheets(doc)}
        self.validate(state)
        state["descriptor"] = logical_metadata(descriptor, metadata)
        self.docs[uid] = state
        return descriptor

    def acquire_private(self, doc, before, path, create):
        if doc is None:
            raise CadError("document_unconfirmed", "КОМПАС не выдал интерфейс новой фоновой копии.")
        ref = drawing.reference(doc)
        matches = [item for item in self.listed() if drawing.reference(item) == ref]
        if (any(drawing.reference(old) == ref or old == doc for old in before) or matches != [doc]
                or int(doc.DocumentType) != 1 or drawing.sdk_flag(doc.Visible) or drawing.sdk_flag(doc.ReadOnly)
                or document_path(doc) != (None if create else path)):
            raise CadError("document_unconfirmed", "Не подтверждена принадлежность нового скрытого документа.")

    def open_document(self, name, create, metadata):
        self.port.verify()
        shared = metadata.get("shared_document", False)
        if type(shared) is not bool or (shared and (create or not name)):
            raise CadError("invalid_action", "Для attach нужен путь уже открытого сохранённого CDW.")
        source = open_source(self.workspace, name, create)
        for uid, state in list(self.docs.items()):
            if not create and state["path"] == source and state["shared"] is shared:
                try:
                    self.managed(state["descriptor"])
                except CadError as exc:
                    if not shared or exc.code != "stale_document":
                        raise
                    # The owner may have reopened the same path in a new tab.
                    # Registration below will validate the live handle and mint a fresh uid.
                    del self.docs[uid]
                    continue
                return logical_metadata(state["descriptor"], metadata)
        if shared:
            file_state(source)
            matches = [doc for doc in self.listed() if document_path(doc) == source]
            if len(matches) != 1 or not drawing.sdk_flag(matches[0].Visible):
                raise CadError("shared_document_missing", "По выбранному пути нужен один открытый видимый чертёж.")
            return self.register(matches[0], source, source, metadata, create=False, shared=True)

        self.workspace.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(dir=self.workspace, prefix="kompas-shared-"))
        work = workdir / source.name
        if not create:
            atomic_copy_new(source, work)
        before = self.listed()
        focus = self.focus()
        self.still_focused(focus)
        docs = self.port.app.Documents
        self.require_idle(focus[0])
        doc = docs.Add(1, False) if create else docs.Open(str(work), False, False)
        self.acquire_private(doc, before, work, create)
        try:
            self.still_focused(focus)
            if create:
                if cdw_path(self.workspace, work) != work or work.exists():
                    raise CadError("file_exists", "Путь новой рабочей копии занят.")
                doc.SaveAs(str(work))
            self.still_focused(focus)
            descriptor = self.register(doc, work, None if create else source, metadata, create=create, shared=False)
            self.still_focused(focus)
            return descriptor
        except BaseException:
            # Even rollback only addresses the proven new, still hidden document. An
            # unexpected redirection to another named file revokes that authority.
            self.port.verify()
            if (not drawing.sdk_flag(doc.Visible) and document_path(doc) in (None, work)
                    and sum(item == doc for item in self.listed()) == 1):
                doc.Close(0)
                for uid, state in list(self.docs.items()):
                    if state["doc"] == doc:
                        del self.docs[uid]
            raise

    def snapshot(self, descriptor):
        state = self.managed(descriptor)
        views = self.view_context(state)
        result = NativeSession.read_held(self, state, descriptor, read_only=state["shared"],
                                         window_view=state["shared"], restore_matrix=state["shared"],
                                         view_catalog=(None, {k: dict(v) for k, v in views[0].items()}, views[1])
                                         if not state["shared"] else None)
        self.validate(state)
        if (views != self.view_context(state) or result["modified"] != drawing.sdk_flag(state["doc"].Changed)
                or result.get("change_stamp") != native_change_stamp(self.port, state["doc"])):
            raise CadError("stale_revision", "Во время чтения изменились вид или состояние чертежа.")
        state["views"] = views
        # View numbers and names can both be reused after a deletion. Include the
        # native ref in the revision that the user grants for this open document.
        for name, handle in views[1].items():
            result["views"][name]["native_ref"] = drawing.reference(handle)
        # A's active tab is independent of the addressed B. The common reader's
        # active_document field is meaningful only in the exclusive backend.
        result.pop("active_document", None)
        result["document_ref"] = state["ref"]
        return result

    read_bounds = NativeSession.read_bounds

    def prepare_edit(self, descriptor):
        """Check whether the owner's document accepts an API operation before taking consent."""
        self.writable(self.managed(descriptor))

    def writable(self, state):
        if drawing.sdk_flag(state["doc"].ReadOnly):
            raise CadError("read_only", "Выбранный чертёж открыт только для чтения.")
        if state["shared"]:
            self.require_idle(state["doc"])

    def selected_view(self, state, name):
        metadata, handles, active = self.view_context(state)
        old_meta, old_handles, old_active = state["views"]
        if name not in handles or name not in old_handles:
            raise CadError("unknown_view", "Выбранный вид отсутствует в чертеже.")
        if (handles[name] != old_handles[name] or metadata[name] != old_meta[name]
                or (state["shared"] and active != old_active)):
            raise CadError("stale_revision", "Выбранный или текущий вид изменился после осмотра.")
        return handles[name]

    def create(self, descriptor, op, bindings, expected_scope=None):
        state = self.managed(descriptor)
        self.writable(state)
        plan_sheet({"mode":"shared", "sheets":native_sheets(state["doc"])}, 1)
        if expected_scope is not None:
            from .workflow_observations import normalize_snapshot, scope
            current = normalize_snapshot(self.snapshot(descriptor), descriptor, "api")
            if digest(scope(current)) != expected_scope:
                raise CadError("stale_revision", "Перед записью изменился выбранный чертёж.",
                               {"phase":"before_write", "write_status":"not_applied"})
        target = self.selected_view(state, op["view"])
        self.writable(state)
        ref = drawing.put_entity(self.port, target, op, bindings)
        self.validate(state)
        self.writable(state)
        self.selected_view(state, op["view"])
        return ref

    def create_checked(self, descriptor, op, bindings, expected_scope):
        return self.create(descriptor, op, bindings, expected_scope)

    def create_batch_checked(self, descriptor, ops, expected_scope, guard):
        from .batch_workflow import KINDS

        with drawing.edit_preflight():
            state = self.managed(descriptor)
            doc = state["doc"]
            if state["shared"] or drawing.sdk_flag(doc.Visible):
                raise CadError("batch_unavailable", "Для пакетной записи требуется скрытый документ моста.")
            self.writable(state)
            if any(op["op"] not in KINDS or op["depends_on"] or op["writer"] != "api" for op in ops):
                raise CadError("batch_unsupported", "Требуются независимые операции API.")
            before = drawing.require_edit_scope(self.snapshot(descriptor), descriptor, expected_scope)
            plan_sheet({"mode": "shared", "sheets": before["sheets"]}, 1)
            targets = {v: self.selected_view(state, v) for v in {op["view"] for op in ops}}
            known_refs = set(before["objects"])
            del before
        # Pin the document, views and their typed Add collections inside this one STA call.
        # No lookup by active window, and no search through previously created primitives.
        caches = {v: {} for v in targets}
        receipt = {"attempted": 0, "refs": {}}
        try:
            for op in ops:
                guard()
                if (drawing.sdk_flag(doc.Visible) or document_path(doc) != state["path"]
                        or drawing.reference(doc) != state["ref"] or file_state(state["path"]) != state["disk"]):
                    raise CadError("ownership_changed", "Изменилась принадлежность скрытого документа.")
                self.writable(state)
                view = op["view"]
                receipt["attempted"] += 1
                ref = drawing.put_entity(self.port, targets[view], op, {}, collection_cache=caches[view])
                if ref in known_refs:
                    raise CadError("ambiguous_reference", "КОМПАС вернул ранее существовавшую ссылку.")
                known_refs.add(ref)
                receipt["refs"][op["id"]] = ref
            self.validate(state)
        except Exception as exc:
            receipt.update(error=getattr(exc, "code", type(exc).__name__), message=str(exc))
        return receipt

    def edit_checked(self, descriptor, ref, op, bindings, expected_scope, guard):
        with drawing.edit_preflight():
            state = self.managed(descriptor)
            self.writable(state)
            before = drawing.require_edit_scope(self.snapshot(descriptor), descriptor, expected_scope)
            plan_sheet({"mode": "shared", "sheets": before["sheets"]}, 1)
            view = self.selected_view(state, op["view"])

        def still_current():
            self.validate(state)
            self.writable(state)
            self.selected_view(state, op["view"])
            guard()

        result = drawing.edit_entity(self.port, view, ref, op, bindings, still_current, before["objects"].get(ref))
        self.validate(state)
        self.writable(state)
        self.selected_view(state, op["view"])
        return result

    def checkpoint(self, descriptor, destination):
        state = self.managed(descriptor)
        path, doc = state["path"], state["doc"]
        target = cdw_path(self.workspace, destination)
        if target.exists() or target == path:
            raise CadError("file_exists", "Для контрольной копии требуется новое имя.")
        if not state["shared"]:
            self.writable(state)
            doc.Save()
            state["disk"] = self.validate(state, check_disk=False)
            if drawing.sdk_flag(doc.Changed):
                raise CadError("save_unconfirmed", "У рабочей копии остались несохранённые изменения.")
            atomic_copy_new(path, target)
            return {"basis":"private_document_save"}

        self.require_idle(doc)
        dirty = drawing.sdk_flag(doc.Changed)
        disk_hash = file_hash(path)
        persist = self.port.persist_file(doc)
        if persist is None and dirty:
            raise CadError("shared_save_required", "Сохраните общий чертёж в КОМПАСе, вызовите cad_inspect "
                           "и повторите cad_checkpoint с новой редакцией.",
                           {"reason":"save_copy_interface_unavailable", "original_saved":False})
        with tempfile.TemporaryDirectory(dir=self.workspace, prefix="kompas-checkpoint-") as stage_dir:
            stage = Path(stage_dir) / "copy.cdw"
            if persist is None:
                atomic_copy_new(path, stage)
                basis = "saved_file_copy"
            else:
                # COM IPersistFile::Save(path, FALSE) is specifically Save A Copy As.
                # KOMPAS does not promise that every CDW exposes IPersistFile.
                current = persist.GetCurFile()
                if not current or not Path(current).is_absolute() or Path(current).resolve() != path:
                    raise CadError("save_unconfirmed", "Интерфейс сохранения относится к другому пути.")
                persist.Save(str(stage), False)
                if persist.GetCurFile() != current:
                    raise CadError("save_unconfirmed", "После экспорта изменилось имя открытого файла.")
                basis = "open_document_copy"
            self.validate(state)
            if (drawing.sdk_flag(doc.Changed) != dirty or file_hash(path) != disk_hash
                    or not stage.is_file() or not stage.stat().st_size or stage.stat().st_nlink != 1
                    or (basis == "saved_file_copy" and file_hash(stage) != disk_hash)):
                raise CadError("save_unconfirmed", "Не подтверждена контрольная копия прежней редакции.")
            atomic_copy_new(stage, target)
        return {"basis":basis}

    def render_region(self, descriptor, region):
        from .native_preview import render
        state = self.managed(descriptor)
        views = self.view_context(state)
        if region["view"] not in views[0]:
            raise CadError("unknown_view", "Выбранный вид отсутствует в чертеже.")
        try:
            result = render(self.port, state["doc"], views[0][region["view"]], region)
        except CadError:
            raise
        except Exception as exc:
            raise CadError("preview_unavailable", "Адресный экспорт растра из чертежа недоступен.") from exc
        self.validate(state)
        if self.view_context(state) != views:
            raise CadError("stale_revision", "Во время экспорта изменились виды чертежа.")
        return result

    def observe_ui_target(self, path, document_uid=None, binding=None):
        from .ui_command_port import observe_ui_target
        return observe_ui_target(self, path, document_uid, binding)

    def prepare_ui(self, descriptor):
        state = self.managed(descriptor)
        doc = state["doc"]
        self.writable(state)
        if not drawing.sdk_flag(doc.Visible):
            # Visible is read-only in v24. Reopening visibly would invalidate references.
            raise CadError("ui_target_hidden", "Сохраните контрольную копию, откройте её в КОМПАСе "
                           "и подключите через attach для работы с окном.")
        active, view, _frame, foreground = self.focus()
        if active != doc or foreground != int(self.port.app.MainWindowHandle):
            raise CadError("ui_target_inactive", "Выберите вкладку присоединённого CDW и выведите КОМПАС на передний план.")
        if state["views"][2] != view:
            raise CadError("stale_revision", "После осмотра изменился текущий вид выбранного чертежа.")
        return {"document_uid":descriptor["document_uid"], "document_ref":state["ref"],
                "active_view":int(view.Number), "foreground":foreground}

    def close(self):
        for state in self.docs.values():
            if state["shared"]:
                continue
            try:
                self.validate(state)
                self.writable(state)
                state["doc"].Close(1)  # kdSaveChanges, only a verified hidden private file
            except Exception:
                continue
        if self.port.child is not None:
            self.port.quit_private_if_empty()


class SharedBackend(NativeBackend):
    mode = "shared"

    def __init__(self, workspace: Path, trial=True, *, private=False):
        super().__init__(workspace, trial=trial)
        self.private = private

    def capabilities(self):
        caps = super().capabilities()
        if self.private:
            for operation in caps.values():
                for spec in (operation, *operation.get("variants", {}).values()):
                    if "writers" in spec:
                        spec["writers"] = [c for c in spec["writers"] if c == "api"]
                    for key, channels in spec.get("readers", {}).items():
                        spec["readers"][key] = [c for c in channels if c != "ui_properties"]
        return caps

    def _start_session(self, method, args):
        attach = method == "open_document" and args[2].get("shared_document") is True
        options = {"private": True} if self.private else {}
        port = SharedPort.start(allow_launch=not attach and method != "observe_ui_target", **options)
        try:
            return SharedSession(self.workspace.resolve(), port)
        except BaseException:
            if port.child is not None:
                port.quit_private_if_empty()
            port.close()
            raise

    def open_document(self, path, create, metadata):
        if self.private and metadata.get("shared_document"):
            raise CadError("private_session", "В отдельном процессе доступны только собственные скрытые копии.")
        if "shared_document" in metadata:
            flag = metadata["shared_document"]
            if type(flag) is not bool or (flag and (create or not path)):
                raise CadError("invalid_action", "Для attach нужен путь уже открытого сохранённого CDW.")
        return super().open_document(path, create, metadata)

    def prepare_ui(self, descriptor):
        if self.private:
            raise CadError("private_session", "Передача окна отключена в отдельном процессе.")
        return self._call("prepare_ui", descriptor)

    def observe_ui_target(self, path, document_uid=None, binding=None):
        if self.private:
            raise CadError("private_session", "В отдельном процессе недоступен осмотр пользовательского окна.")
        return self._call("observe_ui_target", path, document_uid, binding)

    def create_checked(self, descriptor, op, bindings, expected_scope):
        return self._call("create_checked", descriptor, op, bindings, expected_scope)

    def create_batch_checked(self, descriptor, ops, expected_scope, guard):
        return self._call("create_batch_checked", descriptor, ops, expected_scope, guard)

    def prepare_edit(self, descriptor):
        return self._call("prepare_edit", descriptor)
