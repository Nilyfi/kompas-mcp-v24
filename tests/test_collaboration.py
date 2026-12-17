import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from kompas_mcp24.common import CadError


PROJECT = Path(__file__).resolve().parents[1]


def exercise_windows_panel(directory):
    """A separate process and non-input Win32 desktop keep all test windows away from the user."""
    import ctypes
    from ctypes import wintypes

    win = ctypes.WinDLL("user32", use_last_error=True)
    win.CreateDesktopW.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p,
                                   wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p)
    win.CreateDesktopW.restype = wintypes.HANDLE
    win.SetThreadDesktop.argtypes = (wintypes.HANDLE,)
    win.GetActiveWindow.restype = wintypes.HWND
    win.SetActiveWindow.argtypes = (wintypes.HWND,)
    win.IsWindowVisible.argtypes = (wintypes.HWND,)
    desktop = win.CreateDesktopW("KompasPanelTest-" + uuid.uuid4().hex, None, None, 0, 0x10000000, None)
    if not desktop or not win.SetThreadDesktop(desktop):
        print("Windows не предоставила изолированный рабочий стол для теста.")
        return 77
    try:
        import tkinter as tk
    except ImportError:
        print("Tk не установлен.")
        return 77
    from kompas_mcp24.collaboration import SharedControl
    from kompas_mcp24.control_panel import ControlPanel, _show_window

    control = SharedControl(directory)
    drawing = tk.Tk()
    drawing.update()
    original_hwnd = int(drawing.wm_frame(), 0)
    win.SetActiveWindow(original_hwnd)
    assert win.GetActiveWindow() == original_hwnd
    root = tk.Tk()
    root.withdraw()
    panel = ControlPanel(root, control)
    _show_window(root)
    root.update()
    assert root.winfo_ismapped() and win.IsWindowVisible(int(root.wm_frame(), 0))
    assert win.GetActiveWindow() == original_hwnd, "Показ панели сменил активное окно."

    control.offer_edit_target("старый.cdw", "old")
    panel.refresh()
    selected = control.offer_edit_target("текущий.cdw", "current")
    panel.buttons["grant-session"].invoke()
    assert control.status()["edit_session"] is None, "Устаревший клик выдал доступ к другой вкладке."
    panel.refresh()
    panel.buttons["grant-session"].invoke()
    assert control.status()["edit_session"]["target_id"] == selected["target_id"]
    panel.refresh()
    panel.buttons["revoke-session"].invoke()
    assert control.status()["edit_session"] is None

    scope = dict(document="чертёж.cdw", revision="r1", kind="ui", owner="fixture", operation="Контур / дуга")
    previous = control.request(**scope)
    panel.refresh()
    assert panel.values["document"].get() == "чертёж.cdw"
    assert panel.values["operation"].get() == "Контур / дуга"
    assert "disabled" in panel.buttons["grant-edit"].state()
    control.cancel(previous["id"])
    current = control.request(**scope)
    panel.buttons["grant-ui"].invoke()
    assert control.status()["request"]["state"] == "waiting", "Старая кнопка одобрила новый запрос."
    panel.buttons["grant-ui"].invoke()
    assert control.status()["window_owner"] == "reserved"
    control.take(current["id"], **scope)
    panel.refresh()
    panel.buttons["pause"].invoke()
    assert control.status()["paused"]
    assert win.GetActiveWindow() == original_hwnd, "Обновление статуса сменило активное окно."
    root.destroy()
    drawing.destroy()
    return 0


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.now = 10_000
        self.scope = dict(document="демо.cdw", operation="Вид 1 / контур / дуга", revision="r1",
                          kind="edit", owner="session-a/run-1")

    def control(self):
        from kompas_mcp24.collaboration import SharedControl
        return SharedControl(self.directory, clock=lambda: self.now)

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "kompas_mcp24.control_panel", "--state-dir", str(self.directory), *args],
            cwd=PROJECT, capture_output=True, encoding="utf-8", timeout=10,
            env={**os.environ, "PYTHONUTF8": "1"},
        )

    def assert_error(self, code, func, *args, **kwargs):
        with self.assertRaises(CadError) as raised:
            func(*args, **kwargs)
        self.assertEqual(raised.exception.code, code)
        return raised.exception.details

    def take(self, control, scope):
        handoff = control.request(**scope)
        control.grant(handoff["id"], scope["kind"])
        return handoff["id"], control.take(handoff["id"], **scope)

    def test_panel_command_can_report_unknown_before_server_has_started(self):
        result = self.cli("status")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(result.stdout)
        self.assertEqual((status["state"], status["window_owner"], status["request"]),
                         ("unknown", "unknown", None))

    def test_implicit_directory_uses_the_shared_server_default_under_localappdata(self):
        result = subprocess.run([sys.executable, "-m", "kompas_mcp24.control_panel", "pause"],
                                cwd=PROJECT, capture_output=True, encoding="utf-8", timeout=10,
                                env={**os.environ, "PYTHONUTF8": "1", "LOCALAPPDATA": str(self.directory)})
        self.assertEqual(result.returncode, 0, result.stderr)
        from kompas_mcp24.collaboration import SharedControl
        expected = self.directory / "KompasMcpV24" / "shared" / "state"
        self.assertTrue(SharedControl(expected).status()["paused"])

    @unittest.skipUnless(sys.platform == "win32", "Проверяется управление фокусом Windows.")
    def test_visible_windows_panel_keeps_active_window_and_approves_only_displayed_request(self):
        cmd = ("import sys; sys.path.insert(0, 'tests'); from test_collaboration import exercise_windows_panel; "
               "raise SystemExit(exercise_windows_panel(sys.argv[1]))")
        result = subprocess.run([sys.executable, "-c", cmd, str(self.directory)], cwd=PROJECT,
                                capture_output=True, encoding="utf-8", timeout=15,
                                env={**os.environ, "PYTHONUTF8": "1"})
        if result.returncode == 77:
            self.skipTest(result.stdout.strip())
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_ui_fallback_explains_missing_tk_and_shows_human_cli(self):
        command = ("import sys; sys.modules['tkinter'] = None; "
                   "from kompas_mcp24.control_panel import gui_main; raise SystemExit(gui_main())")
        result = subprocess.run([sys.executable, "-c", command, "--state-dir", str(self.directory)],
                                cwd=PROJECT, capture_output=True, encoding="utf-8", timeout=10,
                                env={**os.environ, "PYTHONUTF8": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Tk", result.stderr)
        self.assertIn("status", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_new_process_can_pause_while_main_journal_and_writer_are_locked(self):
        control = self.control()
        with closing(sqlite3.connect(self.directory / "journal.sqlite3")) as journal, \
             closing(sqlite3.connect(self.directory / "writer.sqlite3")) as writer:
            journal.execute("BEGIN EXCLUSIVE")
            writer.execute("BEGIN EXCLUSIVE")
            result = self.cli("pause")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(json.loads(result.stdout)["paused"])
        self.assert_error("shared_paused", control.check)
        self.assert_error("shared_paused", control.request, **self.scope)
        self.assertEqual(self.cli("resume").returncode, 0)
        control.check()

    def test_background_report_shows_file_operation_and_ages_without_fabricating_window_ownership(self):
        control = self.control()
        control.publish(document=self.scope["document"], operation=self.scope["operation"],
                        state="Читает копию", owner="session-a")
        status = control.status()
        self.assertEqual((status["document"], status["operation"], status["activity"]["state"]),
                         ("демо.cdw", "Вид 1 / контур / дуга", "Читает копию"))
        self.assertEqual(status["window_owner"], "human")
        self.now += 10_000
        stale = self.control().status()
        self.assertEqual((stale["state"], stale["window_owner"]), ("stale", "unknown"))
        self.assertEqual(stale["document"], "демо.cdw")

    def test_approval_is_bound_to_every_scope_field_and_is_consumed_once(self):
        control = self.control()
        request = control.request(**self.scope)
        self.assertEqual(self.control().request(**self.scope)["id"], request["id"])
        details = self.assert_error("shared_handoff_required", control.take, request["id"], **self.scope)
        self.assertEqual(details["request_id"], request["id"])
        self.assert_error("shared_scope_mismatch", control.grant, request["id"], "ui")
        control.grant(request["id"], "edit")
        for key, other in dict(document="чужой.cdw", revision="r2", owner="session-b",
                               operation="Другая группа", kind="ui").items():
            with self.subTest(key=key):
                self.assert_error("shared_scope_mismatch", control.take, request["id"],
                                  **{**self.scope, key: other})
        fence = self.control().take(request["id"], **self.scope)
        self.assertEqual(control.status()["window_owner"], "human")
        self.assertNotIn(fence, json.dumps(control.status()))
        self.assert_error("shared_busy", control.take, request["id"], **self.scope)
        control.check(fence)
        self.assertTrue(control.finish(fence))
        self.assertFalse(control.finish(fence))
        replacement = control.request(**self.scope)
        self.assertNotEqual(replacement["id"], request["id"])
        self.assert_error("shared_handoff_required", control.take, replacement["id"], **self.scope)

    def test_session_approval_matches_only_one_live_attachment_and_never_approves_the_window(self):
        writer, panel, other = self.control(), self.control(), self.control()
        target = writer.offer_edit_target(self.scope["document"], "open-1")
        grant = panel.grant_session(target["target_id"])["edit_session"]
        scoped = {**self.scope, "document_id": "open-1"}
        request = writer.request(**scoped)
        self.assertEqual(request["state"], "granted")
        fence = writer.take(request["id"], **scoped)
        writer.finish(fence)
        for client, scope in [(writer, {**self.scope, "kind": "ui"}),
                              (writer, {**scoped, "document": "different.cdw"}),
                              (writer, {**scoped, "document_id": "reopened"}),
                              (other, scoped)]:
            with self.subTest(scope=scope):
                waiting = client.request(**scope)
                self.assertEqual(waiting["state"], "waiting")
                client.cancel(waiting["id"])
        other.end_session()
        self.assertEqual(panel.status()["edit_session"]["id"], grant["id"])
        writer.end_session()
        self.assertIsNone(panel.status()["edit_session"])

    def test_session_pause_revoke_and_late_owner_click_at_an_operation_boundary(self):
        writer, panel = self.control(), self.control()
        target = writer.offer_edit_target(self.scope["document"], "doc")
        grant = panel.grant_session(target["target_id"])["edit_session"]
        scoped = {**self.scope, "document_id": "doc"}
        panel.pause()
        self.assert_error("shared_paused", writer.request, **scoped)
        panel.resume()
        request = writer.request(**scoped)
        fence = writer.take(request["id"], **scoped)
        panel.revoke_session(grant["id"])
        self.assert_error("shared_stale", writer.check, fence)
        writer.finish(fence)
        self.assertEqual(writer.request(**scoped)["state"], "waiting")
        new_target = writer.offer_edit_target(self.scope["document"], "new-open")
        self.assert_error("shared_stale", panel.grant_session, target["target_id"])
        replacement = panel.grant_session(new_target["target_id"])["edit_session"]
        self.assertNotEqual(replacement["id"], grant["id"])
        self.assert_error("shared_stale", panel.revoke_session, grant["id"])

    def test_owner_cli_can_grant_and_revoke_the_displayed_attachment(self):
        writer = self.control()
        target = writer.offer_edit_target("лист.cdw", "tab")
        reply = self.cli("grant-session", target["target_id"])
        self.assertEqual(reply.returncode, 0, reply.stderr)
        grant = json.loads(reply.stdout)["edit_session"]
        self.assertEqual(grant["document"], "лист.cdw")
        self.assertEqual(self.cli("revoke-session", grant["id"]).returncode, 0)
        self.assertIsNone(writer.status()["edit_session"])

    def test_upgrading_a_one_time_grant_keeps_the_current_edit_revocable(self):
        from kompas_mcp24.collaboration import SharedControl
        for started in (False, True):
            with self.subTest(started=started), tempfile.TemporaryDirectory(dir=self.directory) as directory:
                writer, panel = SharedControl(directory), SharedControl(directory)
                target = writer.offer_edit_target(self.scope["document"], "tab")
                scope = {**self.scope, "document_id": "tab"}
                request = writer.request(**scope)
                panel.grant(request["id"], "edit")
                fence = writer.take(request["id"], **scope) if started else None
                grant = panel.grant_session(target["target_id"])["edit_session"]
                panel.revoke_session(grant["id"])
                if started:
                    self.assert_error("shared_stale", writer.check, fence)
                    writer.finish(fence)
                else:
                    self.assert_error("shared_stale", writer.take, request["id"], **scope)
                writer.end_session()

    def test_unknown_native_write_requires_resolution_and_new_consent(self):
        writer = self.control()
        target = writer.offer_edit_target(self.scope["document"], "doc")
        writer.grant_session(target["target_id"])
        scope = {**self.scope, "document_id": "doc"}
        request = writer.request(**scope)
        writer.finish(writer.take(request["id"], **scope), uncertain=True)
        self.assertIsNone(writer.status()["edit_session"])
        self.assert_error("shared_stale", writer.grant_session, target["target_id"])
        writer.release(request["id"])
        self.assertEqual(writer.request(**scope)["state"], "waiting")

    def test_pending_edit_keeps_its_panel_target_and_disconnect_releases_unused_request(self):
        writer, other, panel = self.control(), self.control(), self.control()
        first = writer.offer_edit_target(self.scope["document"], "tab-a")
        request = writer.request(**self.scope, document_id="tab-a")
        second = other.offer_edit_target("другой.cdw", "tab-b")
        self.assertEqual(panel.status()["edit_target"]["target_id"], first["target_id"])
        self.assert_error("shared_stale", panel.grant_session, second["target_id"])
        self.assertEqual(panel.grant_session(first["target_id"])["request"]["id"], request["id"])
        writer.end_session()
        status = panel.status()
        self.assertEqual(status["edit_target"]["target_id"], second["target_id"])
        self.assertIsNone(status["edit_session"])
        self.assertEqual(status["request"]["state"], "cancelled")
        # A one-off pending edit from a disconnected client must not occupy the next connection either.
        other.request(**{**self.scope, "document": "другой.cdw"}, document_id="tab-b")
        other.end_session()
        self.assertEqual(panel.status()["request"]["state"], "cancelled")

    def test_same_grant_has_exactly_one_winner_across_sqlite_connections(self):
        first, second = self.control(), self.control()
        request = first.request(**self.scope)
        first.grant(request["id"], "edit")
        ready = threading.Barrier(2)

        def attempt(control):
            ready.wait(timeout=5)
            try:
                return "active", control.take(request["id"], **self.scope)
            except CadError as exc:
                return exc.code, None

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, [first, second]))
        self.assertCountEqual([r[0] for r in results], ["active", "shared_busy"])
        first.check(next(fence for _, fence in results if fence))

    def test_ui_owner_moves_only_after_explicit_separate_grant_and_stale_owner_needs_resolution(self):
        control = self.control()
        scope = {**self.scope, "kind": "ui"}
        request = control.request(**scope)
        self.assertEqual(control.status()["window_owner"], "human")
        self.assert_error("shared_scope_mismatch", control.grant, request["id"], "edit")
        control.grant(request["id"], "ui")
        self.assertEqual(control.status()["window_owner"], "reserved")
        fence = control.take(request["id"], **scope)
        active = control.status()
        self.assertEqual(active["window_owner"], "assistant")
        self.assertGreaterEqual(active["request"]["expires_at"] - self.now, 300)
        self.assert_error("shared_busy", control.release, request["id"])
        self.now = active["request"]["expires_at"]
        stale = control.status()
        self.assertEqual((stale["state"], stale["window_owner"], stale["request"]["kind"]),
                         ("stale", "unknown", "ui"))
        self.assert_error("shared_stale", control.check, fence)
        self.assert_error("shared_stale", control.request, **self.scope)
        control.release(request["id"])
        _, newer = self.take(control, self.scope)
        self.assertFalse(control.finish(fence))
        control.check(newer)

    def test_pause_revokes_grant_and_does_not_let_resume_resurrect_inflight_operation(self):
        control = self.control()
        request = control.request(**self.scope)
        control.grant(request["id"], "edit")
        control.pause()
        control.resume()
        self.assert_error("shared_stale", control.take, request["id"], **self.scope)
        active, fence = self.take(control, {**self.scope, "kind": "ui"})
        control.pause()
        stopping = control.status()
        self.assertTrue(stopping["paused"])
        self.assertEqual(stopping["request"]["state"], "stopping")
        self.assertEqual(stopping["window_owner"], "returning")
        self.assert_error("shared_paused", control.check, fence)
        control.resume()
        self.assert_error("shared_stale", control.check, fence)
        self.assert_error("shared_busy", control.release, active)
        self.assertTrue(control.finish(fence, uncertain=True))
        self.assertFalse(control.finish(fence))
        self.assertEqual((control.status()["state"], control.status()["window_owner"]),
                         ("uncertain", "unknown"))
        self.assert_error("shared_stale", control.request, **self.scope)
        control.release(active)
        self.assertEqual(control.status()["window_owner"], "human")

    def test_double_click_does_not_extend_grant_and_expired_approval_never_applies_to_retry(self):
        control = self.control()
        request = control.request(**self.scope)
        approved = control.grant(request["id"], "edit")
        self.now += 1
        self.assertEqual(control.grant(request["id"], "edit")["expires_at"], approved["expires_at"])
        self.now = approved["expires_at"]
        self.assertEqual(control.status()["state"], "expired")
        self.assert_error("shared_stale", control.take, request["id"], **self.scope)
        retry = control.request(**self.scope)
        self.assertNotEqual(retry["id"], request["id"])
        self.assert_error("shared_stale", control.grant, request["id"], "edit")
        self.assert_error("shared_handoff_required", control.take, retry["id"], **self.scope)

    def test_invalidation_cancels_only_an_unstarted_grant_for_a_changed_document(self):
        control = self.control()
        request = control.request(**self.scope)
        control.grant(request["id"], "edit")
        self.assertFalse(control.invalidate("чужой.cdw", revision="r2"))
        self.assertFalse(control.invalidate(self.scope["document"], revision="r1"))
        self.assertTrue(control.invalidate(self.scope["document"], revision="r2"))
        self.assert_error("shared_stale", control.take, request["id"], **self.scope)
        active, fence = self.take(control, {**self.scope, "revision": "r2"})
        self.assertFalse(control.invalidate(self.scope["document"], revision="r3"))
        self.assertFalse(control.cancel(request["id"]))
        self.assertFalse(control.cancel(active))
        control.check(fence)

    def test_human_cli_grant_uses_displayed_request_id_and_kind(self):
        from kompas_mcp24.collaboration import SharedControl
        control = SharedControl(self.directory)
        scope = {**self.scope, "kind": "ui"}
        request = control.request(**scope)
        wrong = self.cli("grant-edit", request["id"])
        self.assertNotEqual(wrong.returncode, 0)
        self.assertEqual(json.loads(wrong.stderr)["code"], "shared_scope_mismatch")
        result = self.cli("grant-ui", request["id"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["window_owner"], "reserved")
        self.assertTrue(control.finish(control.take(request["id"], **scope)))


if __name__ == "__main__":
    unittest.main()
