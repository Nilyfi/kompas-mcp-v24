"""Publish a staged simulation without overwriting a concurrent editor save."""

import errno
import hashlib
import os
import signal
import sqlite3
import uuid
from contextlib import ExitStack, closing, contextmanager, suppress

from .common import CadError


def _conflict(message, *, status="not_applied", recovery=None):
    details = {"write_status": status}
    if recovery is not None:
        details["recovery_path"] = str(recovery)
    return CadError("write_conflict", message, details)


def _directory(path):
    # The filesystem applies the same case/Unicode name rules as it does to
    # the drawing. Case aliases share a lock on case-insensitive volumes.
    return path.parent / ".cad24-publish" / path.name


@contextmanager
def _gate(directory):
    # Serializes recovery and publication by MCP processes. External editors do
    # not take this lock: only exclusive creation of the public name protects it.
    with ExitStack() as holders:
        try:
            lock = directory / "lock"
            if directory.resolve() != directory or lock.resolve() != lock:
                raise _conflict("Путь служебного каталога автономного документа изменён.")
            directory.mkdir(parents=True, exist_ok=True)
            conn = holders.enter_context(closing(sqlite3.connect(lock, timeout=5)))
            conn.execute("BEGIN IMMEDIATE")
        except (OSError, sqlite3.Error) as exc:
            raise _conflict("Не удалось получить доступ к журналу публикации автономного документа.") from exc
        yield


def _sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _restore(path, previous):
    """Never replace a newer name. Keep both versions when the editor won."""
    try:
        os.link(previous, path)
    except FileExistsError:
        recovered = previous.with_name(uuid.uuid4().hex + ".recovered.cad24.json")
        previous.rename(recovered)
        _sync_directory(previous.parent)
        return recovered
    _sync_directory(path.parent)
    previous.unlink()
    return None


def _recover(path, directory):
    previous = directory / "previous.cad24.json"
    if previous.exists():
        try:
            recovered = _restore(path, previous)
        except OSError as exc:
            raise _conflict("Не удалось вернуть файл после прерванной публикации.",
                            status="unknown", recovery=previous) from exc
        if recovered is not None:
            raise _conflict("После прерванной записи сохранены обе редакции.",
                            status="unknown", recovery=recovered)
    (directory / "ready").unlink(missing_ok=True)

    # A filesystem without mandatory protection for already-open writers
    # keeps the actual displaced inode. A late write through an old descriptor
    # remains readable, including after a restart.
    for watched in directory.glob("*.watched.cad24.json"):
        expected = watched.name.split(".", 1)[0]
        with watched.open("rb") as old:
            if hashlib.file_digest(old, "sha256").hexdigest() != expected:
                raise _conflict("Редактор записал изменения через ранее открытый файл. Сохранены обе редакции.",
                                status="unknown", recovery=watched)


def read_current(path):
    directory = _directory(path)
    if not directory.exists():
        try:
            return path.read_bytes()
        except FileNotFoundError:
            if not directory.exists():
                raise
    with _gate(directory):
        _recover(path, directory)
        return path.read_bytes()


def publish_new(path, staged):
    directory = _directory(path)
    with _gate(directory):
        _recover(path, directory)
        try:
            os.link(staged, path)
        except FileExistsError as exc:
            raise CadError("file_exists", "Файл с таким именем уже существует.") from exc
        _sync_directory(path.parent)


@contextmanager
def _guard_displaced(path):
    if os.name == "nt":
        import _winapi
        import msvcrt

        # FILE_SHARE_READ | FILE_SHARE_DELETE permits our final unlink but
        # denies writers, including existing handles that permitted the rename.
        handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1 | 4, 0,
                                    _winapi.OPEN_EXISTING, 0, 0)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _winapi.CloseHandle(handle)
            raise
        with os.fdopen(fd, "rb") as old:
            yield old, True
        return

    import fcntl

    with path.open("rb") as old:
        guarded = False
        if hasattr(fcntl, "F_SETLEASE") and hasattr(fcntl, "F_SETSIG"):
            try:
                # This descriptor refers to a private recovery name. If it
                # has another hard link, use the normally ignored SIGURG for
                # lease-break notification instead of terminating on SIGIO.
                fcntl.fcntl(old, fcntl.F_SETSIG, signal.SIGURG)
                fcntl.fcntl(old, fcntl.F_SETLEASE, fcntl.F_RDLCK)
                guarded = True
            except OSError as exc:
                if exc.errno not in {errno.EPERM, errno.EACCES, errno.EINVAL, errno.ENOSYS, errno.ENOTSUP}:
                    raise
        yield old, guarded


def publish(path, staged, expected):
    directory = _directory(path)
    previous = directory / "previous.cad24.json"
    ready = directory / "ready"
    with _gate(directory):
        _recover(path, directory)
        try:
            # Establish support for hard links on this volume before moving
            # anyone's file. This private link also survives process death.
            os.link(staged, ready)
            _sync_directory(directory)
            _sync_directory(directory.parent)
            _sync_directory(path.parent)
            # Capture the file occupying this name at the instant of the
            # rename. There is no earlier stat/hash check on which this relies.
            path.rename(previous)
        except OSError as exc:
            ready.unlink(missing_ok=True)
            raise _conflict("Не удалось подготовить публикацию или исходный файл занят редактором.") from exc

        status = "not_applied"
        try:
            _sync_directory(directory)
            _sync_directory(path.parent)
            with _guard_displaced(previous) as (old, guarded):
                if old.read() != expected:
                    raise _conflict("Редактор сохранил другую редакцию автономного документа.")
                # An editor that saved or recreated the public name in the
                # meantime wins. Neither this step nor rollback can replace it.
                try:
                    os.link(ready, path)
                except FileExistsError:
                    raise _conflict("Редактор сохранил новую редакцию во время публикации.")
                except OSError:
                    status = "unknown"
                    raise
                status = "unknown"
                _sync_directory(path.parent)
                if guarded:
                    previous.unlink()
            if not guarded:
                checksum = hashlib.sha256(expected).hexdigest()
                watched = directory / f"{checksum}.{uuid.uuid4().hex}.watched.cad24.json"
                previous.rename(watched)
                _recover(path, directory)
            _sync_directory(directory)
        except (OSError, CadError) as exc:
            recovery = None
            if previous.exists():
                try:
                    recovery = _restore(path, previous)
                except OSError:
                    recovery = previous
            if isinstance(exc, CadError) and recovery is None:
                raise
            raise _conflict("Публикация прервана. Проверьте сохранённую редакцию документа.",
                            status=status, recovery=recovery) from exc
        finally:
            # A restarted publisher removes this private link under its gate.
            with suppress(OSError):
                ready.unlink(missing_ok=True)
