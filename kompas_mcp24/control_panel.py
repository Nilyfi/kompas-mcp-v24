"""Local desktop panel and a command-line equivalent, independent of CAD and MCP."""

import argparse
import json
import os
import sys
import time
from pathlib import Path

from .collaboration import SharedControl
from .common import CadError


_STATES = {
    "unknown": "Агент ещё не сообщил о работе.",
    "attached": "Подключён открытый чертёж.",
    "waiting": "Ожидается ваше согласие на указанную операцию.",
    "granted": "Согласие выдано. Агент может начать операцию.",
    "active": "Агент выполняет указанную операцию.",
    "stopping": "Ожидается завершение уже начатого шага.",
    "stale": "От агента давно не поступало сведений.",
    "expired": "Срок запроса или согласия истёк. Для начала нужен новый запрос.",
    "uncertain": "Исход операции неизвестен. Проверьте, завершился ли шаг.",
    "released": "Человек отозвал передачу или подтвердил завершение шага.",
    "finished": "Агент завершил операцию.",
    "cancelled": "Запрос отозван.",
    "paused": "Пауза включена. Агент проверит её перед следующей операцией.",
}
_WINDOW = {"unknown": "Владелец неизвестен", "human": "У пользователя",
           "reserved": "Передано агенту. Он может начать шаг с мышью и клавиатурой",
           "assistant": "У агента на время этого шага",
           "returning": "Возврат пользователю ожидает завершения шага"}


def _state_text(status):
    state, request = status["state"], status["request"]
    if state == "reported":
        return status["activity"]["state"]
    if state == "stale" and request:
        text = "Истёк срок начатого шага. Проверьте, завершилась ли операция."
    else:
        text = _STATES[state]
    return "Пауза включена. " + text if status["paused"] and state != "paused" else text


class ControlPanel:
    def __init__(self, root, control):
        from tkinter import StringVar, ttk

        self.root = root
        self.control = control
        self.request_id = None
        root.title("КОМПАС · Совместная работа")
        root.columnconfigure(0, weight=1)
        frame = ttk.Frame(root, padding=14)
        frame.grid(sticky="nsew")
        frame.columnconfigure(1, weight=1)
        fields = [("state", "Состояние"), ("document", "Файл"), ("operation", "Операция"),
                  ("window", "Окно и мышь"), ("session", "Доступ к API-правке"),
                  ("revision", "Редакция"), ("time", "Время")]
        self.values = {}
        for row, (key, label) in enumerate(fields):
            self.values[key] = StringVar(root)
            ttk.Label(frame, text=label).grid(row=row, column=0, sticky="nw", padx=(0, 12), pady=3)
            ttk.Label(frame, textvariable=self.values[key], wraplength=460, justify="left").grid(
                row=row, column=1, sticky="nw", pady=3)

        actions = ttk.Frame(frame)
        actions.grid(row=len(fields), columnspan=2, sticky="w", pady=(10, 2))
        self.buttons = {}
        for index, (key, label) in enumerate([
                ("pause", "Пауза"), ("resume", "Продолжить"),
                ("grant-edit", "Передать правку"), ("grant-ui", "Передать окно")]):
            button = ttk.Button(actions, text=label, command=lambda key=key: self.act(key))
            button.grid(row=0, column=index, padx=(0, 6))
            self.buttons[key] = button
        for index, (key, label) in enumerate([("grant-session", "Разрешить на сеанс"),
                                               ("revoke-session", "Отозвать доступ к чертежу")]):
            button = ttk.Button(actions, text=label, command=lambda key=key: self.act(key))
            button.grid(row=1, column=2 * index, columnspan=2, sticky="w", pady=(6, 0))
            self.buttons[key] = button
        release = ttk.Button(actions, text="Отозвать передачу", command=lambda: self.act("release"))
        release.grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))
        self.buttons["release"] = release
        self.notice = StringVar(root)
        ttk.Label(frame, textvariable=self.notice, foreground="#8b241f", wraplength=540).grid(
            row=len(fields) + 1, columnspan=2, sticky="w")
        ttk.Label(frame, text=f"Папка состояния · {control.db.parent}", wraplength=540).grid(
            row=len(fields) + 2, columnspan=2, sticky="w", pady=(6, 0))
        self.poll()

    def refresh(self):
        try:
            status = self.control.status()
        except CadError as exc:
            self.request_id = None
            self.target_id = self.grant_id = None
            for variable in self.values.values():
                variable.set("Нет сведений")
            self.values["state"].set(exc.message)
            self.values["window"].set(_WINDOW["unknown"])
            for button in self.buttons.values():
                button.state(["disabled"])
            return
        request = status["request"] or {}
        self.request_id = request.get("id")
        target = status.get("edit_target") or {}
        grant = status.get("edit_session") or {}
        self.target_id, self.grant_id = target.get("target_id"), grant.get("id")
        enabled_here = bool(grant and grant["target_id"] == self.target_id)
        session_text = "Ожидается подключение к общему чертежу"
        if grant:
            session_text = "Разрешено до отключения · " + grant["document"]
        if target and not enabled_here:
            selected = "Для разрешения выбран · " + target["document"]
            session_text = session_text + "\n" + selected if grant else selected
        phase = request.get("state")
        timestamp = request.get("expires_at")
        if timestamp is not None:
            stamp = "Срок до " + time.strftime("%H:%M:%S", time.localtime(timestamp))
        else:
            updated = request.get("updated_at", (status["activity"] or {}).get("updated_at"))
            stamp = time.strftime("%d.%m.%Y %H:%M:%S", time.localtime(updated)) if updated is not None else "Нет сведений"
        texts = {"state": _state_text(status), "document": status["document"] or "Нет сведений",
                 "operation": status["operation"] or "Нет сведений", "window": _WINDOW[status["window_owner"]],
                 "revision": request.get("revision") or "Нет передачи", "time": stamp, "session": session_text}
        for key, value in texts.items():
            self.values[key].set(value)
        waiting = phase == "waiting" and not status["paused"]
        permitted = {"pause": not status["paused"], "resume": status["paused"],
                     "grant-edit": waiting and request["kind"] == "edit",
                     "grant-ui": waiting and request["kind"] == "ui",
                     "grant-session": bool(target) and not enabled_here and not status["paused"]
                                      and phase not in ("stopping", "stale", "uncertain"),
                     "revoke-session": bool(grant),
                     "release": phase in ("waiting", "granted", "expired", "stale", "uncertain")}
        self.buttons["release"].configure(text="Подтвердить завершение шага" if phase in ("stale", "uncertain")
                                         else "Отозвать передачу")
        for key, enabled in permitted.items():
            self.buttons[key].state(["!disabled" if enabled else "disabled"])

    def act(self, command):
        # Use the displayed ID. A newly arriving request must never inherit an earlier click.
        try:
            displayed = {"grant-session": self.target_id, "revoke-session": self.grant_id}
            _command(self.control, command, displayed.get(command, self.request_id))
            self.notice.set("")
        except CadError as exc:
            self.notice.set(exc.message)
        self.refresh()

    def poll(self):
        self.refresh()
        self.root.after(500, self.poll)


def _show_window(root):
    # Realize the withdrawn frame first. Tk's Windows "wm state normal" maps it with
    # SW_SHOWNOACTIVATE; "wm deiconify" would additionally raise it and request focus.
    root.update_idletasks()
    root.wm_state("normal")


def run_panel(control):
    try:
        import tkinter as tk
    except ImportError as exc:
        raise CadError("panel_unavailable", "Для окна нужен Tk (tkinter). Доступны команды status, pause и resume.") from exc
    try:
        root = tk.Tk()
        root.withdraw()
        ControlPanel(root, control)
        _show_window(root)
        root.mainloop()
    except tk.TclError as exc:
        raise CadError("panel_unavailable", "Окно Tk недоступно. Используйте status, pause, resume, grant-edit и grant-ui.") from exc


def _command(control, action, request_id):
    if action == "pause":
        return control.pause()
    if action == "resume":
        return control.resume()
    if action == "release":
        return control.release(request_id)
    if action == "grant-session":
        return control.grant_session(request_id)
    if action == "revoke-session":
        return control.revoke_session(request_id)
    if action in ("grant-edit", "grant-ui"):
        control.grant(request_id, "ui" if action == "grant-ui" else "edit")
    return control.status()


def _show_startup_error(message):
    """pythonw has no stderr. A small modeless Win32 notice also works without Tcl/Tk."""
    import ctypes
    from ctypes import wintypes as w

    win = ctypes.WinDLL("user32", use_last_error=True)
    create = win.CreateWindowExW
    create.restype = w.HWND
    create.argtypes = (w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD, ctypes.c_int, ctypes.c_int,
                       ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, w.LPVOID)
    # WS_EX_NOACTIVATE | WS_EX_APPWINDOW. The standard STATIC class needs no callback.
    hwnd = create(0x08040000, "STATIC", "КОМПАС · Панель недоступна", 0x00C80006,
                  -2147483648, 0, 620, 145, None, None, None, None)
    if not hwnd:
        return
    create(0, "STATIC", message, 0x50000080, 12, 12, 575, 80, hwnd, None, None, None)
    win.SetWindowPos.argtypes = (w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT)
    win.SetWindowPos(hwnd, None, 0, 0, 0, 0, 0x0057)  # SHOWWINDOW | NOACTIVATE | NOZORDER | NOMOVE | NOSIZE
    win.IsWindow.argtypes = (w.HWND,)
    msg = w.MSG()
    while win.IsWindow(hwnd) and win.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        win.TranslateMessage(ctypes.byref(msg))
        win.DispatchMessageW(ctypes.byref(msg))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Управление совместной работой с КОМПАС. Без команды открывается панель.")
    default_dir = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "KompasMcpV24" / "shared" / "state"
    parser.add_argument("--state-dir", default=default_dir, type=Path, help="Каталог состояния общего MCP-сервера.")
    actions = parser.add_subparsers(dest="action", metavar="команда")
    for command, description in [("status", "Показать состояние."), ("pause", "Поставить на паузу."),
                                 ("resume", "Разрешить продолжение.")]:
        actions.add_parser(command, help=description)
    for command, description in [("grant-edit", "Передать одну правку."), ("grant-ui", "Передать окно на один шаг."),
                                 ("grant-session", "Разрешить API-правку выбранного чертежа до отключения."),
                                 ("revoke-session", "Отозвать разрешение на сеанс."),
                                 ("release", "Отозвать согласие или подтвердить завершение прерванного шага.")]:
        sub = actions.add_parser(command, help=description)
        identifier = {"grant-session": "edit_target.target_id", "revoke-session": "edit_session.id"}
        sub.add_argument("request_id", help=f"Идентификатор {identifier.get(command, 'request.id')} из status.")
    args = parser.parse_args(argv)
    try:
        control = SharedControl(args.state_dir)
        if args.action is None:
            run_panel(control)
        else:
            status = _command(control, args.action, getattr(args, "request_id", None))
            print(json.dumps(status, ensure_ascii=False, indent=2))
    except CadError as exc:
        if sys.stderr is not None:
            print(json.dumps(exc.as_dict(), ensure_ascii=False), file=sys.stderr)
        elif sys.platform == "win32":
            _show_startup_error(exc.message)
        return 1
    return 0


# Both package entry points accept the same state directory and command-line arguments.
gui_main = main


if __name__ == "__main__":
    # Keep subprocess output predictable under redirected Windows pipes.
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty():
            stream.reconfigure(encoding="utf-8")
    raise SystemExit(main())
