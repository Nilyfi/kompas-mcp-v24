"""Model one API7 application with independently addressable document objects."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from kompas_mcp24.common import CadError
from test_native import Collection, TestDocument, TestPort, TestView


class Document(TestDocument):
    def __init__(self, docs, path, ref, visible, readonly=False):
        super().__init__(str(path))
        self.docs, self.Reference = docs, ref
        self.Visible, self.ReadOnly = visible, readonly
        self.IsActiveProcessRunning = self.Changed = False
        self.view.Reference = ref + 10000
        self.closed = self.saves = 0
        self.LayoutSheets[0].Format = SimpleNamespace(FormatWidth=10., FormatHeight=10.)
        self.persist = None
        doc = self
        class Frame:
            Active = property(lambda self: docs.active_tab is doc)
            def GetHWND(self):
                return 5000 + ref
        self.DocumentFrames = Collection([Frame()] if visible else [])

    def Save(self):
        self.saves += 1
        Path(self.PathName).write_bytes(b"saved private drawing")
        self.Changed = False
        return True

    def SaveAs(self, filename):
        self.PathName = filename
        return self.Save()

    def Close(self, options):
        if options == 1 and self.Changed:
            self.Save()
        self.closed += 1
        self.docs.remove(self)
        return True

    def GetInterface(self, kind):
        assert kind == 10130
        settings = SimpleNamespace()
        def dimensions(held):
            side = round(10 / 25.4 * settings.Resolution)
            return held is self, 10., 10., side, side
        settings.CalcRasterGabarits = dimensions
        return settings

    def GetDocumentGabarit(self):
        return True, 0., 0., 10., 10.

    def SaveAsToRasterFormat(self, filename, settings):
        import io
        from PIL import Image
        assert settings.RasterFormat == 3 and settings.Scale == 1 and not settings.SaveWorkArea
        assert settings.ReturnResultAsArrayBytes and filename == ""
        side = round(10 / 25.4 * settings.Resolution)
        encoded = io.BytesIO()
        Image.new("RGB", (side, side), (self.Reference % 256, 0, 0)).save(encoded, format="PNG")
        settings.ResultArrayBytes = memoryview(encoded.getvalue())
        return True


class Documents(Collection):
    def __init__(self):
        super().__init__()
        self.issued = []
        self.open_hook = None

    def Open(self, filename, visible, readonly):
        doc = Document(self, filename, 700 + len(self.issued), visible, readonly)
        self.issued.append(doc)
        self.append(doc)
        if self.open_hook:
            return self.open_hook(doc)
        return doc

    def Add(self, kind, visible):
        assert kind == 1
        return self.Open("", visible, False)


class SharedTests(unittest.TestCase):
    def setUp(self):
        from kompas_mcp24.native_shared import SharedBackend
        self.temp = tempfile.TemporaryDirectory(prefix="shared-cad24-model-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.port = TestPort()
        self.port.MainWindowHandle = self.foreground = 854
        self.port.foreground = lambda: self.foreground
        self.port.child = None
        self.port.persist_file = lambda doc: doc.persist
        self.docs = self.port.Documents = Documents()
        self.path_a = self.root / "owner.cdw"
        self.path_a.write_bytes(b"owner disk A")
        self.a = Document(self.docs, self.path_a, 501, True)
        self.docs.append(self.a)
        self.docs.active_tab = self.a
        self.port.ActiveDocument = self.a
        self.port.Quit = lambda: self.fail("Quit on owner's application")
        self.backend = SharedBackend(self.root)
        start = patch("kompas_mcp24.native_shared.SharedPort.start", return_value=self.port)
        self.start = start.start()
        self.addCleanup(start.stop)
        self.addCleanup(self.backend.close)
        self.circle = {"op":"circle","view":"main","params":{"center":[3., 4.],"radius":2.}}

    def attach(self):
        return self.backend.open_document(str(self.path_a), False, {"shared_document":True})

    def private(self):
        return self.backend.open_document("agent.cdw", True, {})

    def test_writing_hidden_b_while_human_draws_in_a_needs_no_focus(self):
        desc = self.private()
        self.assertIs(desc["shared_document"], False)
        self.assertFalse(self.docs.issued[0].Visible)
        self.a.IsActiveProcessRunning = True
        self.foreground = 871
        ref = self.backend.create(desc, self.circle, {})
        snap = self.backend.snapshot(desc)
        self.assertEqual(snap["objects"][ref]["properties"]["center"], [3., 4.])
        self.assertNotIn("active_document", snap)
        target = self.root / "checkpoint.cdw"
        self.assertEqual(self.backend.checkpoint(desc, str(target))["basis"], "private_document_save")
        self.assertEqual(target.read_bytes(), b"saved private drawing")
        self.backend.close()
        self.assertEqual((self.a.closed, self.a.saves, self.a.view.ObjectCount), (0, 0, 0))
        self.assertEqual(self.docs, [self.a])
        self.assertIs(self.port.ActiveDocument, self.a)

    def test_open_uses_copy_even_if_source_is_open_and_explicit_attach_reads_live(self):
        self.a.Changed = True
        own = self.backend.open_document(str(self.path_a), False, {})
        self.assertNotEqual(own["path"], str(self.path_a))
        self.assertEqual(Path(own["path"]).read_bytes(), self.path_a.read_bytes())
        desc = self.attach()
        self.assertTrue(desc["shared_document"])
        self.assertNotEqual(desc["document_uid"], own["document_uid"])
        self.assertEqual(self.attach()["document_uid"], desc["document_uid"])
        self.assertTrue(self.backend.snapshot(desc)["modified"])
        self.assertEqual(len(self.docs.issued), 1)
        self.backend.close()
        self.assertEqual((self.a.closed, self.a.saves), (0, 0))

    def test_attach_never_uses_active_document_as_fallback(self):
        other = self.root / "closed.cdw"
        other.write_bytes(b"closed")
        with self.assertRaises(CadError):
            self.backend.open_document(str(other), False, {"shared_document":True})
        with self.assertRaises(CadError):
            self.backend.open_document(str(self.root.parent / "outside.cdw"), False, {"shared_document":True})
        self.docs.append(Document(self.docs, self.path_a, 665, True))
        with self.assertRaises(CadError):
            self.attach()
        self.assertFalse(self.docs.issued)
        self.assertEqual((self.a.closed, self.a.saves), (0, 0))

    def test_reused_native_reference_and_path_do_not_bind_to_reopened_tab(self):
        desc = self.attach()
        self.docs[0] = Document(self.docs, self.path_a, self.a.Reference, True)
        with self.assertRaises(CadError):
            self.backend.create(desc, self.circle, {})
        self.assertEqual(self.docs[0].view.ObjectCount, 0)
        self.assertEqual(self.a.view.ObjectCount, 0)
        fresh = self.attach()
        self.assertNotEqual(fresh["document_uid"], desc["document_uid"])
        with self.assertRaises(CadError):
            self.backend.snapshot(desc)

    def test_forged_ownership_path_uid_and_read_only_cannot_write(self):
        desc = self.attach()
        for changed in ({"shared_document":False}, {"instance":"other"}, {"document_uid":"other"},
                        {"path":str(self.root / "other.cdw")}):
            with self.subTest(changed=changed), self.assertRaises(CadError):
                self.backend.create({**desc, **changed}, self.circle, {})
        self.a.ReadOnly = True
        self.assertTrue(self.backend.snapshot(desc)["complete"])
        with self.assertRaises(CadError):
            self.backend.create(desc, self.circle, {})
        self.assertEqual(self.a.view.ObjectCount, 0)

    def test_changing_focus_to_foreign_document_does_not_block_addressed_write(self):
        desc = self.attach()
        other = Document(self.docs, "", 432, True)
        self.docs.append(other)
        self.docs.active_tab = other
        self.port.ActiveDocument = other
        self.foreground = 982
        other.IsActiveProcessRunning = True
        ref = self.backend.create(desc, self.circle, {})
        self.assertIn(ref, self.backend.snapshot(desc)["objects"])
        self.assertEqual(self.a.view.ObjectCount, 1)
        self.assertEqual(other.view.ObjectCount, 0)
        self.assertIs(self.port.ActiveDocument, other)

    def test_command_or_replaced_target_view_blocks_shared_write(self):
        desc = self.attach()
        self.a.IsActiveProcessRunning = True
        with self.assertRaises(CadError):
            self.backend.create(desc, self.circle, {})
        self.a.IsActiveProcessRunning = False
        self.backend.snapshot(desc)
        views = self.a.ViewsAndLayersManager.Views
        views[0] = views.ActiveView = TestView()  # same number, name and geometry
        with self.assertRaises(CadError):
            self.backend.create(desc, self.circle, {})
        self.assertEqual(self.a.view.ObjectCount + views[0].ObjectCount, 0)

    def test_hidden_create_during_interactive_command_never_issues_add(self):
        self.a.IsActiveProcessRunning = True
        with self.assertRaises(CadError):
            self.private()
        self.assertFalse(self.docs.issued)

    def test_background_view_is_addressable_without_a_window_current_view(self):
        def hidden_without_active(doc):
            doc.ViewsAndLayersManager.Views.ActiveView = None
            return doc
        self.docs.open_hook = hidden_without_active
        desc = self.private()
        ref = self.backend.create(desc, self.circle, {})
        snap = self.backend.snapshot(desc)
        self.assertTrue(snap["scope_complete"], snap["warnings"])
        self.assertIn(ref, snap["objects"])

    def test_changed_date_rejects_a_torn_read_of_an_already_dirty_shared_drawing(self):
        self.a.Changed = True
        self.a.LastChangeDate = 45450.
        desc = self.attach()
        get_objects = self.a.view.Objects
        def edit_during_inventory(kind):
            self.a.LastChangeDate += .0001
            return get_objects(kind)
        self.a.view.Objects = edit_during_inventory
        with self.assertRaises(CadError) as changed:
            self.backend.snapshot(desc)
        self.assertEqual(changed.exception.code, "stale_revision")

    def test_open_returning_owner_and_open_stealing_focus_cannot_save_owner(self):
        self.docs.open_hook = lambda doc: self.a
        with self.assertRaises(CadError):
            self.private()
        self.assertEqual((self.a.PathName, self.a.saves, self.a.closed), (str(self.path_a), 0, 0))
        def steal(doc):
            self.port.ActiveDocument = doc
            self.docs.active_tab = None
            return doc
        self.docs.open_hook = steal
        with self.assertRaises(CadError):
            self.private()
        self.assertEqual((self.a.saves, self.a.closed), (0, 0))

    def test_automation_current_document_can_change_with_the_same_visible_frame(self):
        def blind_api_open(doc):
            self.port.ActiveDocument = doc
            return doc
        self.docs.open_hook = blind_api_open
        desc = self.private()
        self.assertFalse(desc["visible"])
        self.assertIs(self.docs.active_tab, self.a)
        self.assertIsNot(self.port.ActiveDocument, self.a)

    def test_shared_read_borrows_then_restores_geometry_matrix_without_update(self):
        obj = SimpleNamespace(Reference=141, DrawingObjectType=2, DrawingObjectParamType=-1,
                              LayerNumber=0, Style=1, Xc=13., Yc=14., Radius=3.)
        self.a.view.Circles.append(obj)
        snap = self.backend.snapshot(self.attach())
        self.assertEqual(snap["objects"]["141"]["properties"]["center"], [13.,14.])
        self.assertEqual(obj.DrawingObjectParamType, -1)
        self.assertFalse(self.a.Changed)

    def test_checked_write_detects_an_intervening_edit_before_native_mutation(self):
        from kompas_mcp24.common import digest
        from kompas_mcp24.workflow_observations import normalize_snapshot, scope
        desc = self.attach()
        expected = digest(scope(normalize_snapshot(self.backend.snapshot(desc), desc, "api")))
        self.a.view.Circles.append(SimpleNamespace(Reference=141, DrawingObjectType=2, DrawingObjectParamType=-7,
                              LayerNumber=0, Style=1, Xc=13., Yc=14., Radius=3.))
        with self.assertRaises(CadError) as caught:
            self.backend.create_checked(desc,self.circle,{},expected)
        self.assertEqual(caught.exception.code, "stale_revision")
        self.assertEqual(caught.exception.details["write_status"],"not_applied")
        self.assertEqual(self.a.view.ObjectCount,1)

    def test_new_view_with_recycled_number_invalidates_previously_observed_scope(self):
        from kompas_mcp24.common import digest
        from kompas_mcp24.workflow_observations import normalize_snapshot, scope
        desc = self.attach()
        expected = digest(scope(normalize_snapshot(self.backend.snapshot(desc), desc, "api")))
        views = self.a.ViewsAndLayersManager.Views
        views[0] = views.ActiveView = TestView()
        views[0].Reference = self.a.view.Reference + 1
        self.backend.snapshot(desc)
        with self.assertRaises(CadError) as caught:
            self.backend.create_checked(desc, self.circle, {}, expected)
        self.assertEqual(caught.exception.code, "stale_revision")
        self.assertFalse(views[0].ObjectCount)

    def test_shared_checkpoint_preserves_owner_path_dirty_flag_and_disk(self):
        desc = self.attach()
        target = self.root / "shared-copy.cdw"
        self.a.Changed = True
        with self.assertRaises(CadError) as ctx:
            self.backend.checkpoint(desc, str(target))
        self.assertEqual(ctx.exception.code, "shared_save_required")
        self.assertFalse(target.exists())
        def save_copy(filename, remember):
            self.assertIs(remember, False)
            Path(filename).write_bytes(b"current unsaved geometry")
        self.a.persist = SimpleNamespace(GetCurFile=lambda:str(self.path_a), Save=save_copy)
        info = self.backend.checkpoint(desc, str(target))
        self.assertEqual(info["basis"], "open_document_copy")
        self.assertEqual(target.read_bytes(), b"current unsaved geometry")
        self.assertEqual(self.path_a.read_bytes(), b"owner disk A")
        self.assertTrue(self.a.Changed)
        self.assertEqual((self.a.saves, self.a.PathName), (0, str(self.path_a)))

    def test_clean_checkpoint_without_memory_export_identifies_saved_bytes(self):
        desc = self.attach()
        target = self.root / "saved-copy.cdw"
        self.assertEqual(self.backend.checkpoint(desc, str(target))["basis"], "saved_file_copy")
        self.assertEqual(target.read_bytes(), b"owner disk A")
        self.assertEqual(self.a.saves, 0)

    def test_preview_uses_addressed_api7_export_for_background_b(self):
        import base64, io
        from PIL import Image
        desc = self.private()
        result = self.backend.render_region(desc, {"view":"main","bounds":[1, 1, 3, 3]})
        with Image.open(io.BytesIO(base64.b64decode(result["data"]))) as image:
            self.assertEqual(image.getpixel((1,1)), (700 % 256, 0, 0))
        self.assertIs(self.port.ActiveDocument, self.a)

    def test_ui_requires_visible_active_target_and_foreground_main_window(self):
        own = self.private()
        with self.assertRaises(CadError) as hidden:
            self.backend.prepare_ui(own)
        self.assertEqual(hidden.exception.code, "ui_target_hidden")
        desc = self.attach()
        self.backend.prepare_ui(desc)
        self.foreground += 1
        with self.assertRaises(CadError):
            self.backend.prepare_ui(desc)
        self.foreground -= 1
        self.port.ActiveDocument = None
        self.docs.active_tab = None
        with self.assertRaises(CadError):
            self.backend.prepare_ui(desc)
        self.assertIsNone(self.port.ActiveDocument)


class SharedTransportTests(unittest.TestCase):
    def test_attach_only_and_ambiguous_existing_processes_never_launch(self):
        from kompas_mcp24.native_shared import SharedPort
        from test_native_windows import Desktop
        for pids, allow_launch in ((set(), False), ({13, 14}, True)):
            with self.subTest(pids=pids):
                desktop = Desktop([pids])
                with self.assertRaises(CadError):
                    SharedPort.bind(desktop, None, allow_launch=allow_launch)
                self.assertFalse(desktop.launched)

    def test_free_desktop_proves_child_pid_and_shuts_down_only_if_still_empty_and_private(self):
        from kompas_mcp24.native_shared import SharedPort, SharedSession
        from test_native_windows import Desktop
        def connect():
            desktop = Desktop([set(), set(), {101}])
            desktop.app.MainWindowHandle = 15
            desktop.app.Visible = False
            desktop.app.GetSystemVersion = lambda: (True, 24, 0, 0, 0)
            desktop.exited = False
            desktop.app.Quit = lambda: setattr(desktop, "exited", True)
            return desktop, SharedPort.bind(desktop, SimpleNamespace(IsWindowEnabled=lambda hwnd:True),
                                            allow_launch=True)
        for visible, count, expected_quit in ((False, 0, True), (True, 0, False), (False, 2, False)):
            with self.subTest(visible=visible,count=count):
                desktop, port = connect()
                self.assertEqual(port.child.pid, 101)
                session = SharedSession(Path.cwd(), port)
                desktop.app.Visible, desktop.app.Documents.Count = visible, count
                session.close()
                self.assertEqual(desktop.exited, expected_quit)
