"""Windows activation boundary. Imported without touching COM, the registry or processes."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from pathlib import PureWindowsPath
from uuid import UUID

from .common import CadError


def isolation_error(reason):
    return CadError("isolation_unproven", "Не подтверждён отдельный экземпляр КОМПАС.", {"reason": reason})


def api7_cast(desktop, value, interface):
    """Reuse a makepy projection only if v24 already returned the requested interface.

    Concrete drawing interfaces inherit the IDrawingObject members in the v24 TLB.
    Keep the original COM identity and avoid projecting a curve to its base and back
    for each inventory pass. Never cache live COM handles across calls or threads.
    """
    cls = type(value)
    if cls.__module__.startswith("win32com.gen_py.69AC2981-37C0-4379-84FD-5DD2F3C0A520x0x1x0."):
        if cls.__name__ == interface:
            return value
        if interface == "IDrawingObject":
            fields = getattr(cls, "_prop_map_get_", {})
            if ({"DrawingObjectType", "Reference", "LayerNumber", "DrawingObjectParamType"} <= fields.keys()
                    and "DrawingObjectParamType" in getattr(cls, "_prop_map_put_", {})
                    and hasattr(cls, "Update")):
                return value
    return desktop.com.CastTo(value, interface)


class WindowsDesktop:
    """Created only on the worker thread for an explicitly requested trial."""

    def __init__(self):
        import pythoncom
        import win32com.client
        import win32process
        import win32ts

        self.pythoncom = pythoncom
        self.com = win32com.client
        self.process = win32process
        self.ts = win32ts
        self.session = win32ts.ProcessIdToSessionId(os.getpid())
        if self.session == 0:
            raise isolation_error("Требуется интерактивный сеанс Windows.")

    def pids(self):
        rows = self.ts.WTSEnumerateProcesses(self.ts.WTS_CURRENT_SERVER_HANDLE)
        if not any(row[0] == self.session and row[1] == os.getpid() for row in rows):
            raise isolation_error("Не удалось подтвердить полноту списка процессов своего сеанса.")
        return {pid for session, pid, name, _sid in rows
                if session == self.session and name and name.casefold() == "kompas.exe"}

    def launch(self):
        import winreg
        import win32api

        access = winreg.KEY_READ | winreg.KEY_WOW64_64KEY
        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"KOMPAS.Application.5\CLSID", 0, access) as progid:
                value, kind = winreg.QueryValueEx(progid, None)
            if kind != winreg.REG_SZ:
                raise ValueError("CLSID")
            key = rf"CLSID\{{{UUID(value)}}}\LocalServer32"
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, key, 0, access) as registration:
                command, kind = winreg.QueryValueEx(registration, None)
        except (OSError, ValueError) as exc:
            raise isolation_error("Не удалось прочитать регистрацию локального COM-сервера КОМПАС.") from exc
        if kind == winreg.REG_EXPAND_SZ:
            command = os.path.expandvars(command)
        elif kind != winreg.REG_SZ:
            raise isolation_error("Некорректный тип команды зарегистрированного локального COM-сервера.")
        # A registered wrapper or unrecognized switch cannot establish ownership.
        parsed = re.fullmatch(r'\s*(?:"([^"]+\.exe)"|([A-Za-z]:\\[^"]*?\.exe))\s*(?:([-/](?:embedding|automation)))?\s*',
                              command, flags=re.IGNORECASE)
        if not parsed:
            raise isolation_error("Не распознана команда зарегистрированного локального COM-сервера.")
        executable = PureWindowsPath(parsed[1] or parsed[2])
        if not executable.is_absolute() or executable.name.casefold() != "kompas.exe":
            raise isolation_error("Зарегистрированное приложение не является KOMPAS.exe.")
        # WPF's font cache needs WINDIR, which the MCP stdio client omits on Windows.
        environment = os.environ.copy()
        environment["WINDIR"] = win32api.GetWindowsDirectory()
        return subprocess.Popen([str(executable), parsed[3] or "-Embedding"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, close_fds=True, shell=False, env=environment)

    def wait_ready(self, child):
        import ctypes
        from ctypes import wintypes
        import win32api

        handle = win32api.OpenProcess(0x00100400, False, child.pid)
        try:
            result = ctypes.windll.user32.WaitForInputIdle(wintypes.HANDLE(int(handle)), 30000)
            if result != 0 or child.poll() is not None:
                raise isolation_error("Дочерний процесс не подготовил окно за отведённое время.")
        finally:
            handle.Close()

    def bind_child(self, child, timeout=30):
        # Adapted from noki1928/kompas-mcp, kompas.py at 9ebbd007 (MIT).
        # The ROT lookup does not activate a server. Only query it while the exact
        # child is alive and is the only eligible server. MainWindowHandle then
        # independently proves that the published interface belongs to this PID.
        deadline = time.monotonic() + timeout
        while child.poll() is None and self.pids() == {child.pid}:
            try:
                api5 = self.com.GetActiveObject("KOMPAS.Application.5")
            except self.pythoncom.com_error as exc:
                if exc.hresult != -2147221021:  # MK_E_UNAVAILABLE: not yet registered
                    raise
                if time.monotonic() >= deadline:
                    break
                self.pythoncom.PumpWaitingMessages()
                time.sleep(0.1)
                continue
            self.api5 = api5
            return self.com.gencache.EnsureDispatch(api5.ksGetApplication7)
        raise isolation_error("Не опубликован COM-интерфейс единственного запущенного мостом процесса.")

    def window_pid(self, app):
        hwnd = int(app.MainWindowHandle)
        if not hwnd:
            raise isolation_error("Сервер не предоставил дескриптор окна.")
        return self.process.GetWindowThreadProcessId(hwnd)[1]


class WindowsPort:
    def __init__(self, desktop, child, app):
        self.desktop, self.child, self.app = desktop, child, app
        self.pid = child.pid

    @classmethod
    def claim(cls, desktop):
        if desktop.pids():
            raise CadError("kompas_busy", "В этом сеансе Windows уже открыт КОМПАС.")
        child = desktop.launch()
        port = cls(desktop, child, None)
        try:
            desktop.wait_ready(child)
            if child.poll() is not None or desktop.pids() != {child.pid}:
                raise isolation_error("После запуска появился другой процесс или завершился дочерний.")
            port.app = desktop.bind_child(child)
            port.verify()
            if int(port.app.Documents.Count) != 0:
                raise isolation_error("В новом процессе обнаружены ранее открытые документы.")
            return port
        except BaseException as exc:
            port._failed_start(exc)
            raise

    @classmethod
    def start(cls):
        if sys.platform != "win32":
            raise CadError("windows_required", "Физический адаптер требует Windows и Python x64.")
        import struct
        if struct.calcsize("P") != 8:
            raise CadError("windows_required", "Требуется 64-разрядный Python.")
        try:
            desktop = WindowsDesktop()
        except ImportError as exc:
            raise CadError("com_unavailable", "Для испытания нужен пакет pywin32.") from exc
        com = desktop.pythoncom
        com.CoInitializeEx(com.COINIT_APARTMENTTHREADED)
        try:
            return cls.claim(desktop)
        except BaseException:
            com.CoUninitialize()
            raise

    def verify(self):
        if (self.child.poll() is not None or self.desktop.pids() != {self.pid}
                or self.desktop.window_pid(self.app) != self.pid):
            raise isolation_error("Окно, набор процессов или PID не соответствуют запущенному экземпляру.")

    def pump(self):
        self.desktop.pythoncom.PumpWaitingMessages()

    def cast(self, obj, interface):
        return api7_cast(self.desktop, obj, interface)

    def doc2d(self, doc):
        self.verify()
        active = self.desktop.api5.ActiveDocument2D
        if active is None or int(active.reference) != int(doc.Reference):
            raise isolation_error("API5 и API7 указывают на разные документы.")
        return active

    def _quit_empty_child(self):
        """Gracefully release a proven empty child, including failed STA startup."""
        try:
            if self.child.poll() is not None:
                return "exited"
            if self.app is None:
                if self.desktop.pids() != {self.pid}:
                    return "ownership_unconfirmed"
                # A readiness error can precede obtaining the interface. Probe the ROT once.
                self.app = self.desktop.bind_child(self.child, timeout=0)
            self.verify()
            count = self.app.Documents.Count
            if type(count) is not int or count != 0 or self.app.ActiveDocument is not None:
                return "documents_not_empty"
            self.verify()
            self.app.Quit()
            return "quit_requested"
        except Exception:
            return "ownership_or_empty_state_unconfirmed"

    def _failed_start(self, exc):
        cleanup = self._quit_empty_child()
        self.app = self.desktop.api5 = None
        if isinstance(exc, Exception):
            error = exc if isinstance(exc, CadError) else isolation_error(str(exc))
            error.details.update(spawned_pid=self.pid, child_cleanup=cleanup, child_exit_code=self.child.poll())
            if error is not exc:
                raise error from exc

    def close(self, *, startup_error=None):
        try:
            if startup_error is not None:
                self._failed_start(startup_error)
        finally:
            self.app = self.desktop.api5 = None
            self.desktop.pythoncom.CoUninitialize()
