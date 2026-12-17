"""Deferred, single-STA KOMPAS v24 backend. No COM or host inspection on import."""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import native_drawing as drawing
from .common import CadError, inside
from .native_windows import WindowsPort
from .native_layout import configure_layout, read_layout
from .planning import plan_sheet


def cdw_path(root, name):
    # Check the spelling before resolving an existing symlink or Windows ADS.
    raw = Path(name)
    if any(":" in part for part in raw.parts[1 if raw.anchor else 0:]):
        raise CadError("invalid_path", "Альтернативные потоки файлов Windows недопустимы.")
    path = inside(root, raw)
    if path.suffix.casefold() != ".cdw":
        raise CadError("invalid_format", "Для адаптера v24 нужен файл .cdw.")
    return path


def open_source(workspace, name, create):
    source = cdw_path(workspace, name or "drawing.cdw")
    if create and source.exists():
        raise CadError("file_exists", "По указанному пути уже существует чертёж.")
    if not create and not source.is_file():
        raise CadError("file_missing", "Указанная копия CDW не найдена.")
    return source


def recovery_source(workspace, previous):
    source = open_source(workspace, previous["path"], False)
    if Path(previous["path"]) != source or source.stat().st_nlink != 1:
        raise CadError("stale_document", "Путь сохранённого рабочего CDW заменён ссылкой.")
    return source


def atomic_copy_new(source, target):
    """Publish complete bytes to a previously absent name on the same volume."""
    if target.exists():
        raise CadError("file_exists", "По указанному пути уже существует файл.")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".kompas-trial-", suffix=".tmp")
    stage = Path(name)
    try:
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            before = os.fstat(src.fileno())
            shutil.copyfileobj(src, out)
            out.flush()
            os.fsync(out.fileno())
            after = os.fstat(src.fileno())
        if (before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns or
                after.st_size == 0 or stage.stat().st_size != after.st_size):
            raise CadError("unstable_file", "Исходный CDW пуст или изменился во время копирования.")
        try:
            if os.name == "nt":
                os.rename(stage, target)  # Windows rename fails if the destination exists.
            else:
                os.link(stage, target)
        except FileExistsError as exc:
            raise CadError("file_exists", "Имя занято другой записью.") from exc
    finally:
        stage.unlink(missing_ok=True)


def checked_version(app):
    value = app.GetSystemVersion()
    parts = ()
    if isinstance(value, (tuple, list)) and len(value) == 5:
        if value[0] is True:
            parts = value[1:]
        elif value[-1] is True:
            parts = value[:-1]
    if len(parts) != 4 or any(type(n) is not int or n < 0 for n in parts):
        diagnostic = [n for n in value[:8] if type(n) in (bool, int)] if isinstance(value, (tuple, list)) else []
        raise CadError("version_unconfirmed", "Сервер не вернул подтверждённый номер версии SDK.",
                       {"return_type": type(value).__name__, "numeric_fields": diagnostic})
    if parts[0] != 24:
        raise CadError("wrong_version", "Для испытания требуется КОМПАС-3D v24.", {"version": list(parts)})
    return list(parts)


def native_sheets(doc):
    """One-based positions in the SDK's LayoutSheets collection, not stamp text."""
    try:
        count = int(doc.LayoutSheets.Count)
    except Exception:
        return None
    sheets = []
    for index in range(count):
        entry = {"number": index + 1, "name": f"Лист {index + 1}"}
        try:
            entry["layout"] = read_layout(doc.LayoutSheets.Item(index))
        except Exception:
            # Sheet identity is still observed when its optional format interface is absent.
            pass
        sheets.append(entry)
    return sheets


def view_geometry(view):
    return {"origin": drawing.point(view, "X", "Y"), "scale": drawing.number(view.Scale),
            "angle_deg": drawing.number(view.Angle), "native_view": int(view.Number)}


def native_change_stamp(port, doc):
    # LastChangeDate may change while Changed remains true. Some documents lack it.
    try:
        value = port.cast(doc, "IKompasDocument1").LastChangeDate
    except Exception:
        return None
    if type(value) in (int, float) and math.isfinite(value) and value > 0:
        return value
    return None


def all_views(port, doc):
    collection = port.cast(doc, "IKompasDocument2D").ViewsAndLayersManager.Views
    views = {}
    for i in range(int(collection.Count)):
        view = port.cast(collection.Item(i), "IView")
        key = int(view.Number)
        if key in views:
            raise CadError("view_identity", "Обнаружены два вида с одним номером.")
        views[key] = view
    if 0 not in views:
        raise CadError("view_identity", "Не прочитан системный вид чертежа.")
    return collection, views


def configure_views(port, doc, metadata, create):
    if "layout" in metadata:
        if not create:
            raise CadError("invalid_layout", "Оформление через метаданные задаётся только новому чертежу.")
    collection, views = all_views(port, doc)
    names = {}
    expected = metadata.get("views") or {}
    for name, spec in expected.items():
        if not isinstance(name, str) or not name or not isinstance(spec, dict):
            raise CadError("invalid_views", "Проверьте названия и параметры видов.")
        selector = spec.get("native_view", name)
        candidates = [v for n, v in views.items() if selector == n or selector == str(n)
                      or selector == str(v.Name) or (selector == "main" and n == 0)]
        if not candidates and not create and len(views) == 1 and len(expected) == 1 and "native_view" not in spec:
            candidates = [views[0]]
        if not candidates and create and "native_view" not in spec:
            view = port.cast(collection.Add(1), "IView")  # vt_Normal
            view.Name = name
            view.X, view.Y = spec.get("origin", [0., 0.])
            view.Scale = spec.get("scale", 1.)
            view.Angle = spec.get("angle_deg", 0.)
            if not view.Update():
                raise CadError("view_creation_failed", "Не удалось создать запрошенный вид.", {"view": name})
            views[int(view.Number)] = view
            candidates = [view]
        if len(candidates) != 1 or int(candidates[0].Number) in names:
            raise CadError("ambiguous_view", "Нужна однозначная привязка к отдельному виду CDW.",
                           {"view": name, "selector": selector,
                            "hint": "В новом CDW опустите native_view для добавления именованного вида. "
                                    "Для воспроизведения обычных видов используйте blank_metadata."})
        view = candidates[0]
        params = view_geometry(view)
        for key in ("origin", "angle_deg", "scale"):
            if key not in spec:
                continue
            wanted = spec[key] if key == "origin" else [spec[key]]
            observed = params[key] if key == "origin" else [params[key]]
            if len(wanted) != len(observed) or not all(math.isclose(drawing.number(a), b, abs_tol=1e-7)
                                                       for a, b in zip(wanted, observed)):
                raise CadError("view_transform_mismatch", "Преобразование плана отличается от вида CDW.",
                               {"view": name, "field": key, "observed": observed})
        names[int(view.Number)] = name
    if "layout" in metadata:
        # Some stamp fields (for example the scale) reference a named drawing view.
        configure_layout(doc, metadata["layout"])
    return names


def catalog(port, doc, aliases):
    collection, views = all_views(port, doc)
    metadata, handles = {}, {}
    for number, view in views.items():
        name = aliases.get(number) or ("main" if number == 0 else str(view.Name) or f"view-{number}")
        if name in metadata:
            raise CadError("ambiguous_view", "Имена считанных видов не уникальны.", {"view": name})
        handles[name] = view
        geometry = view_geometry(view)
        geometry["native_name"] = str(view.Name)
        for key, prop, convert in (("visible", "Visible", drawing.sdk_flag),
                                   ("background", "Background", drawing.sdk_flag),
                                   ("view_type", "ViewType", int),
                                   ("color", "Color", int)):
            try:
                geometry[key] = convert(getattr(view, prop))
            except AttributeError:
                pass  # Older adapters may not expose display properties.
        metadata[name] = geometry
    return collection, metadata, handles


def logical_metadata(descriptor, metadata):
    if "logical_views" in metadata:
        # These frames belong to the plan. Native view identity and transform
        # remain the observed IView values in descriptor["views"].
        descriptor["logical_views"] = json.loads(json.dumps(metadata["logical_views"], allow_nan=False))
    return descriptor


class NativeSession:
    """The COM interfaces in this class never leave the STA."""

    def __init__(self, workspace, port):
        self.workspace = workspace
        self.port = port
        self.docs = {}
        port.verify()
        self.version = checked_version(port.app)
        if int(port.app.Documents.Count) != 0:
            raise CadError("isolation_unproven", "В новом процессе обнаружены посторонние документы.")
        self.instance = f"kompas24:{port.pid}:{uuid.uuid4().hex}"
        port.app.Visible = True

    def verify_documents(self):
        self.port.verify()
        native = self.port.app.Documents
        if int(native.Count) != len(self.docs):
            raise CadError("foreign_document", "Состав открытых документов изменился.")
        expected = {state["ref"]: state["path"] for state in self.docs.values()}
        for idx in range(int(native.Count)):
            doc = native.Item(idx)
            if expected.get(drawing.reference(doc)) != Path(doc.PathName).resolve():
                raise CadError("foreign_document", "Обнаружен документ за пределами рабочего сеанса.")

    def managed(self, descriptor):
        if descriptor.get("instance") != self.instance or descriptor.get("document_uid") not in self.docs:
            raise CadError("stale_document", "Исходный экземпляр чертежа недоступен.")
        self.verify_documents()
        state = self.docs[descriptor["document_uid"]]
        path = state["path"]
        doc = state["doc"]
        if (path != cdw_path(self.workspace, descriptor["path"]) or path != Path(doc.PathName).resolve()
                or path.stat().st_nlink != 1 or int(doc.DocumentType) != 1):
            raise CadError("stale_document", "Рабочий файл или тип документа изменился.")
        active = self.port.app.ActiveDocument
        if (active is None or drawing.reference(active) != state["ref"]
                or Path(active.PathName).resolve() != path):
            raise CadError("focus_changed", "Сменился активный документ. Запись приостановлена.")
        return state

    def open_document(self, name, create, metadata):
        self.verify_documents()
        source = open_source(self.workspace, name, create)
        for state in self.docs.values():
            if not create and source == state["path"]:
                self.managed(state["descriptor"])
                return logical_metadata(state["descriptor"], metadata)
        # COM never receives the supplied source path. Even a checkpoint opened
        # for re-binding gets its own file and new document-scoped references.
        self.workspace.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="kompas-trial-", dir=self.workspace))
        work = workdir / source.name
        if create:
            doc = self.port.app.Documents.Add(1, True)
            if doc is None or int(doc.DocumentType) != 1:
                raise CadError("document_creation_failed", "Не удалось создать чертёж.")
            doc.SaveAs(str(work))
        else:
            atomic_copy_new(source, work)
            doc = self.port.app.Documents.Open(str(work), True, False)
        if (doc is None or int(doc.DocumentType) != 1 or Path(doc.PathName).resolve() != work
                or not work.is_file() or work.stat().st_size == 0):
            raise CadError("document_unconfirmed", "КОМПАС не подтвердил отдельный рабочий CDW.")
        uid = uuid.uuid4().hex
        state = {"doc": doc, "ref": drawing.reference(doc), "path": work, "aliases": {}}
        self.docs[uid] = state
        state["aliases"] = configure_views(self.port, doc, metadata, create)
        _, views, _ = catalog(self.port, doc, state["aliases"])
        descriptor = {"path": str(work), "mode": "kompas", "instance": self.instance,
                      "document_uid": uid, "views": views, "version": self.version,
                      "pid": self.port.pid, "source_path": None if create else str(source),
                      "sheets": native_sheets(doc)}
        state["descriptor"] = logical_metadata(descriptor, metadata)
        self.managed(descriptor)
        return descriptor

    def open_recovery_copy(self, previous, checksum):
        self.verify_documents()
        source = recovery_source(self.workspace, previous)
        if previous["instance"] == self.instance:
            self.managed(previous)
            raise CadError("document_still_open", "Этот документ доступен в прежнем сеансе. Вызовите cad_inspect.")
        recovery_key = (previous["instance"], previous["document_uid"], source, checksum)
        for state in self.docs.values():
            if state["path"] == source:
                raise CadError("stale_document", "Этот путь уже привязан к другому открытому документу.")
            if state.get("recovery_key") == recovery_key:
                self.managed(state["descriptor"])
                return state["descriptor"]
        descriptor = self.open_document(source, False, {})
        # The saved file can have different transforms or fewer views than the lost in-memory
        # drawing. Reuse its aliases only for surviving native identities, always read its values.
        names = {(view["native_view"], view.get("native_name")): name for name, view in previous["views"].items()}
        views = descriptor["views"]
        aliases = {v["native_view"]: names.get((v["native_view"], v["native_name"]), name) for name, v in views.items()}
        held = self.docs[descriptor["document_uid"]]
        held["recovery_key"] = recovery_key
        if len(set(aliases.values())) == len(views):
            held["aliases"] = aliases
            descriptor["views"] = {aliases[v["native_view"]]: v for v in views.values()}
        return logical_metadata(descriptor, previous)

    def snapshot(self, descriptor):
        return self.read_held(self.managed(descriptor), descriptor)

    def read_bounds(self, descriptor, refs_by_view):
        from .native_bounds import read_bounds
        state = self.managed(descriptor)
        _, _, views = catalog(self.port, state["doc"], state["aliases"])
        result = read_bounds(self.port, state["doc"], views, refs_by_view)
        self.managed(descriptor)
        return result

    def read_held(self, state, descriptor, *, read_only=False, window_view=True, restore_matrix=False,
                  view_catalog=None):
        doc = state["doc"]
        collection, view_metadata, views = view_catalog or catalog(self.port, doc, state["aliases"])
        snap = {"source": "kompas_api7", "path": str(state["path"]), "document_uid": descriptor["document_uid"],
                "instance": self.instance, "views": view_metadata, "objects": {}, "collections": {},
                "active_document": state["ref"], "modified": bool(doc.Changed), "warnings": [], "complete": True}
        snap["sheets"] = native_sheets(doc)
        stamp = native_change_stamp(self.port, doc)
        if stamp is not None:
            snap["change_stamp"] = stamp
        unreadable_refs = set()
        context_observed = True
        if window_view:
            try:
                snap["active_view"] = int(collection.ActiveView.Number)
                if snap["active_view"] not in {v["native_view"] for v in view_metadata.values()}:
                    raise ValueError("Активный вид отсутствует в перечне видов.")
            except Exception as exc:
                snap["warnings"].append({"property": "active_view", "message": str(exc)})
                context_observed = False
        for name, view in views.items():
            rows, warnings, collections, complete, gaps = drawing.inventory(self.port, view, name, read_only=read_only,
                                                                            restore_matrix=restore_matrix)
            if set(snap["objects"]) & rows.keys():
                raise CadError("ambiguous_reference", "Одна ссылка получена в разных видах документа.")
            snap["objects"].update(rows)
            snap["warnings"].extend(warnings)
            snap["collections"][name] = collections
            snap["complete"] &= complete
            unreadable_refs.update(gaps)
        snap["unobserved_refs"] = sorted(unreadable_refs)
        snap["coverage_localized"] = snap["complete"] and context_observed
        snap["scope_complete"] = snap["coverage_localized"] and not unreadable_refs
        return snap

    def create(self, descriptor, op, bindings):
        state = self.managed(descriptor)
        _, _, handles = catalog(self.port, state["doc"], state["aliases"])
        if op["view"] not in handles:
            raise CadError("unknown_view", "Запрошенного вида нет в чертеже.")
        # The UI may have edited the layout since the caller's snapshot.
        plan_sheet({"mode": "kompas", "sheets": native_sheets(state["doc"])}, 1)
        return drawing.put_entity(self.port, handles[op["view"]], op, bindings)

    def edit_checked(self, descriptor, ref, op, bindings, expected_scope, guard):
        with drawing.edit_preflight():
            state = self.managed(descriptor)
            doc = state["doc"]
            before = drawing.require_edit_scope(self.read_held(state, descriptor, restore_matrix=True),
                                                descriptor, expected_scope)
            _, _, handles = catalog(self.port, doc, state["aliases"])
            view = handles[op["view"]]
            plan_sheet({"mode": "kompas", "sheets": before["sheets"]}, 1)

        def still_current():
            self.managed(descriptor)
            collection, views, current = catalog(self.port, doc, state["aliases"])
            if (views != before["views"] or current.get(op["view"]) != view
                    or int(collection.ActiveView.Number) != before.get("active_view")
                    or before["modified"] != drawing.sdk_flag(doc.Changed)
                    or before.get("change_stamp") != native_change_stamp(self.port, doc)):
                raise CadError("stale_revision", "Вид или состояние чертежа изменились во время проверки.")
            if (drawing.sdk_flag(doc.ReadOnly)
                    or drawing.sdk_flag(self.port.cast(doc, "IKompasDocument1").IsActiveProcessRunning)):
                raise CadError("kompas_busy", "Откройте чертёж для записи и завершите текущую команду.")
            guard()

        result = drawing.edit_entity(self.port, view, ref, op, bindings, still_current, before["objects"].get(ref))
        self.managed(descriptor)
        return result

    def checkpoint(self, descriptor, destination):
        state = self.managed(descriptor)
        target = cdw_path(self.workspace, destination)
        if target.exists():
            raise CadError("file_exists", "Для контрольной копии требуется новое имя.")
        doc = state["doc"]
        doc.Save()
        self.managed(descriptor)
        if bool(doc.Changed):
            raise CadError("save_unconfirmed", "Рабочий CDW сохранил флаг изменений.")
        atomic_copy_new(state["path"], target)

    def render_region(self, descriptor, region):
        from .native_preview import render
        state = self.managed(descriptor)
        _, meta, _ = catalog(self.port, state["doc"], state["aliases"])
        if region["view"] not in meta:
            raise CadError("unknown_view", "Для просмотра требуется существующий вид.")
        result = render(self.port, state["doc"], meta[region["view"]], region)
        self.managed(descriptor)
        return result

    def close(self):
        try:
            self.verify_documents()
        except Exception:
            # A different document may have been opened manually. Leave the
            # window and its contents available to the owner.
            return
        for state in list(self.docs.values()):
            doc = state["doc"]
            path = state["path"]
            if path.is_file() and path.stat().st_nlink == 1 and Path(doc.PathName).resolve() == path:
                if not doc.Close(1):  # kdSaveChanges: changes to the worker's own file survive.
                    return
        if int(self.port.app.Documents.Count) == 0:
            self.port.verify()
            self.port.app.Quit()


class NativeBackend:
    mode = "kompas"

    def __init__(self, workspace: Path, trial: bool = False):
        self.workspace = Path(workspace)
        self.trial = trial
        self._lock = threading.Lock()
        self._executor = None
        self._session = None
        self._closed = False
        self._start_error = None

    def capabilities(self):
        return drawing.capabilities()

    def _new_session(self):
        port = WindowsPort.start()
        try:
            return NativeSession(self.workspace.resolve(), port)
        except BaseException as exc:
            port.close(startup_error=exc)
            raise

    def _start_session(self, method, args):
        return self._new_session()

    def _in_sta(self, method, args):
        # Exceptions with tracebacks can keep COM references alive on the calling
        # thread. Only plain values and diagnostic fields cross this boundary.
        try:
            if self._session is None:
                if method == "open_document":
                    open_source(self.workspace, args[0], args[1])
                elif method == "open_recovery_copy":
                    recovery_source(self.workspace, args[0])
                elif method == "observe_ui_target" and self.mode == "shared":
                    if not args or not args[0]:
                        raise CadError("invalid_path", "Для осмотра окна нужен путь к открытому документу.")
                else:
                    raise CadError("stale_document", "Сначала откройте рабочую копию в новом сеансе.")
                if self._start_error is not None:
                    raise CadError(*self._start_error)
                try:
                    self._session = self._start_session(method, args)
                except Exception as exc:
                    # This result is established before launching a process. The owner may exit later.
                    if isinstance(exc, CadError) and exc.code == "kompas_busy":
                        raise
                    self._start_error = ((exc.code, str(exc), exc.details) if isinstance(exc, CadError)
                                         else ("isolation_unproven", str(exc), {}))
                    raise CadError(*self._start_error) from None
            self._session.port.pump()
            value = getattr(self._session, method)(*args)
            return True, json.dumps(value, allow_nan=False, ensure_ascii=False)
        except CadError as exc:
            return False, (exc.code, str(exc), exc.details)
        except Exception as exc:
            return False, ("native_call_failed", str(exc), {"operation": method})

    def _call(self, method, *args):
        with self._lock:
            if self._closed:
                raise CadError("backend_closed", "Рабочий сеанс закрыт.")
            if not self.trial:
                raise CadError("trial_required", "Для открытия физического КОМПАСа нужен явный режим --trial.")
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kompas-v24-sta")
            future = self._executor.submit(self._in_sta, method, args)
        ok, result = future.result()
        if not ok:
            raise CadError(*result)
        return json.loads(result)

    def open_document(self, path: str, create: bool, metadata: dict):
        return self._call("open_document", path, create, metadata)

    def open_recovery_copy(self, previous, checksum):
        return self._call("open_recovery_copy", previous, checksum)

    def snapshot(self, doc):
        return self._call("snapshot", doc)

    def read_bounds(self, doc, refs_by_view):
        return self._call("read_bounds", doc, refs_by_view)

    def create(self, doc, op, bindings):
        return self._call("create", doc, op, bindings)

    def edit_checked(self, doc, ref, op, bindings, expected_scope, guard):
        return self._call("edit_checked", doc, ref, op, bindings, expected_scope, guard)

    def checkpoint(self, doc, destination: str):
        return self._call("checkpoint", doc, destination)

    def render_region(self, doc, region):
        return self._call("render_region", doc, region)

    def _release(self):
        session, self._session = self._session, None
        if session is None:
            return
        port = session.port
        try:
            session.close()
        finally:
            session.docs.clear()
            del session
            port.close()

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            executor = self._executor
            if executor is None:
                return
            release = executor.submit(self._release)
        try:
            release.result()
        finally:
            executor.shutdown()
