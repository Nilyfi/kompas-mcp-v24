"""Windows registration lookup and process ownership, without launching a CAD application."""
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from kompas_mcp24.common import CadError
from kompas_mcp24.native_windows import WindowsDesktop, WindowsPort


class Desktop:
    def __init__(self, inventories, identity=101, open_docs=0):
        self.inventories = iter(inventories)
        self.last = set()
        self.identity = identity
        self.app = SimpleNamespace(Documents=SimpleNamespace(Count=open_docs), ActiveDocument=None,
                                   Quit=self.quit)
        self.pythoncom = SimpleNamespace(CoUninitialize=lambda: None)
        self.launched = False
        self.bound = False
        self.exited = False

    def quit(self):
        self.exited = True

    def pids(self):
        self.last = next(self.inventories, self.last)
        return self.last

    def launch(self):
        self.launched = True
        return SimpleNamespace(pid=101, poll=lambda: 0 if self.exited else None)

    def wait_ready(self, child):
        pass

    def bind_child(self, child, timeout=30):
        self.bound = True
        return self.app

    def window_pid(self, app):
        return self.identity


@unittest.skipUnless(sys.platform == "win32", "Requires the Windows registry")
class RegisteredServerTests(unittest.TestCase):
    def setUp(self):
        import winreg

        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, r"KOMPAS.Application.5\CLSID"):
                pass
            self.desktop = WindowsDesktop()
        except (FileNotFoundError, ImportError):
            self.skipTest("Requires a registered KOMPAS API5 server and pywin32")

    def test_launch_resolves_installed_api5_server_without_activating_it(self):
        with patch("kompas_mcp24.native_windows.subprocess.Popen", side_effect=lambda command, **kw: command):
            command = self.desktop.launch()
        executable = Path(command[0])
        self.assertTrue(executable.is_absolute() and executable.is_file())
        self.assertEqual(executable.name.casefold(), "kompas.exe")
        self.assertIn(command[1].lower(), ("-embedding", "/embedding", "-automation", "/automation"))

    def test_launched_application_receives_windows_directory_with_stdio_environment(self):
        import win32api
        from mcp.client.stdio import get_default_environment

        environment = get_default_environment()
        environment.pop("WINDIR", None)

        def child_windows_directory(command, **options):
            return options.get("env", os.environ).get("WINDIR")

        with patch.dict(os.environ, environment, clear=True), patch(
            "kompas_mcp24.native_windows.subprocess.Popen", side_effect=child_windows_directory
        ):
            windows_directory = self.desktop.launch()
        self.assertEqual(windows_directory, win32api.GetWindowsDirectory())


class IsolationTests(unittest.TestCase):
    def test_failed_readiness_gracefully_quits_only_the_proven_empty_child(self):
        system = Desktop([set(), {101}])
        with patch.object(system, "wait_ready", side_effect=RuntimeError("startup timeout")):
            with self.assertRaises(CadError) as failed:
                WindowsPort.claim(system)
        self.assertTrue(system.exited)
        self.assertEqual(failed.exception.details["spawned_pid"], 101)

    def test_unproven_failed_launch_reports_its_pid_and_preserves_existing_documents(self):
        for system in (Desktop([set(), {101}], open_docs=1), Desktop([set(), {101}], identity=77),
                       Desktop([set(), {101, 77}])):
            with self.subTest(system=system):
                with self.assertRaises(CadError) as failed:
                    WindowsPort.claim(system)
                self.assertEqual(failed.exception.details["spawned_pid"], 101)
                self.assertFalse(system.exited)

    def test_release_after_session_initialization_failure_only_quits_empty_owned_window(self):
        for user_doc in (None, object()):
            with self.subTest(user_doc=user_doc):
                system = Desktop([set(), {101}])
                owned = WindowsPort.claim(system)
                system.app.ActiveDocument = user_doc
                error = CadError("wrong_version", "Expected v24")
                owned.close(startup_error=error)
                self.assertEqual(system.exited, user_doc is None)
                self.assertEqual(error.details["spawned_pid"], 101)

    def test_normal_port_release_leaves_document_and_application_closure_to_its_session(self):
        system = Desktop([set(), {101}])
        WindowsPort.claim(system).close()
        self.assertFalse(system.exited)

    def test_preexisting_process_blocks_before_launching_or_binding(self):
        system = Desktop([{9}])
        with self.assertRaises(CadError) as exc:
            WindowsPort.claim(system)
        self.assertEqual(exc.exception.code, "kompas_busy")
        self.assertFalse(system.launched)
        self.assertFalse(system.bound)

    def test_competing_launch_blocks_before_binding(self):
        system = Desktop([set(), {101, 77}])
        with self.assertRaises(CadError) as exc:
            WindowsPort.claim(system)
        self.assertEqual(exc.exception.code, "isolation_unproven")
        self.assertFalse(system.bound)

    def test_window_must_belong_to_the_exact_spawned_process(self):
        with self.assertRaises(CadError):
            WindowsPort.claim(Desktop([set(), {101}], identity=200))
        with self.assertRaises(CadError):
            WindowsPort.claim(Desktop([set(), {101}], open_docs=1))
        self.assertEqual(WindowsPort.claim(Desktop([set(), {101}])).pid, 101)

    def test_later_second_process_revokes_ownership(self):
        system = Desktop([set(), {101}, {101}, {101, 103}])
        owned = WindowsPort.claim(system)
        with self.assertRaises(CadError):
            owned.verify()
