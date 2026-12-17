"""Read-only inspection accepts only a separately named synthetic snapshot."""
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import patch

from kompas_mcp24.common import CadError
from test_native import Collection, TestDocument, TestPort


class Held(TestDocument):
    def __init__(self, path, ref, visible, readonly, docs):
        super().__init__(str(path))
        self.Reference = ref
        self.Visible, self.ReadOnly = visible, readonly
        self.docs = docs
        self.closed = False

    def Close(self, options):
        assert not self.Visible and self.ReadOnly and options == 0
        self.docs.remove(self)
        self.closed = True
        return True

    def Save(self):
        raise AssertionError("inspection attempted a write")

    def SaveAs(self, *args):
        raise AssertionError("inspection attempted a write")


class InspectionTests(unittest.TestCase):
    def setUp(self):
        from kompas_mcp24.native_inspection import InspectionBackend
        self.temp = tempfile.TemporaryDirectory(prefix="inspect-cad24-fake-")
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.copy = root / "snapshot.cdw"
        self.copy.write_bytes(b"separately saved snapshot")
        original = root / "owner.cdw"
        original.write_bytes(b"unrelated active document")
        self.port = TestPort()
        self.port.foreground = lambda: 452
        self.port.Documents = docs = Collection()
        self.owner = Held(original, 501, True, False, docs)
        docs.append(self.owner)
        self.port.ActiveDocument = self.owner
        self.steal = False
        self.operations = []

        def open_document(path, visible, readonly):
            self.operations.append((path, visible, readonly))
            self.hidden = Held(path, 800, visible, readonly, docs)
            docs.append(self.hidden)
            if self.steal:
                self.port.ActiveDocument = self.hidden
            return self.hidden
        docs.Open = open_document
        self.backend = InspectionBackend(root)
        start = patch("kompas_mcp24.native_inspection.InspectionPort.start", return_value=self.port)
        self.start = start.start()
        self.addCleanup(start.stop)
        self.addCleanup(self.backend.close)

    def idle(self):
        del self.port.Documents[:]
        self.port.ActiveDocument = None

    def test_existing_active_file_and_write_commands_are_rejected(self):
        self.assertEqual(self.backend.capabilities()["circle"]["writers"], [])
        self.start.assert_not_called()
        with self.assertRaises(CadError):
            self.backend.open_document(str(self.copy), True, {})
        with self.assertRaises(CadError):
            self.backend.create({}, {}, {})
        with self.assertRaises(CadError):
            self.backend.checkpoint({}, str(self.copy))
        self.start.assert_not_called()
        with self.assertRaises(CadError):
            self.backend.open_document(self.owner.PathName, False, {})
        self.assertFalse(self.operations)
        self.assertFalse(self.owner.closed)

    def test_hidden_read_only_open_reads_native_type_without_coordinate_setter_and_hashes_copy(self):
        self.idle()
        desc = self.backend.open_document(str(self.copy), False, {})
        self.assertEqual(self.operations, [(str(self.copy.resolve()), False, True)])
        self.assertEqual(desc["sha256"], hashlib.sha256(b"separately saved snapshot").hexdigest())
        self.assertIsNone(self.port.ActiveDocument)
        self.assertEqual(self.backend.mode, "inspect")

        class ReadOnlyCircle:
            Reference, DrawingObjectType, Style, LayerNumber = 12, 2, 1, 0
            Xc, Yc, Radius = 12., 3., 2.25

            @property
            def DrawingObjectParamType(self):
                return -7
        self.hidden.view.Circles.append(ReadOnlyCircle())
        snap = self.backend.snapshot(desc)
        self.assertTrue(snap["complete"], snap["warnings"])
        self.assertEqual(snap["objects"]["12"]["properties"]["center"], [12., 3.])
        self.backend.close()
        self.assertTrue(self.hidden.closed)
        self.assertFalse(self.owner.closed)

    def test_focus_change_during_open_closes_only_owned_read_only_copy(self):
        self.idle()
        self.steal = True
        with self.assertRaises(CadError) as ctx:
            self.backend.open_document(str(self.copy), False, {})
        self.assertEqual(ctx.exception.code, "kompas_busy")
        self.assertTrue(self.hidden.closed)
        self.assertFalse(self.owner.closed)

    def test_file_replacement_and_foreground_change_invalidate_snapshot(self):
        self.idle()
        desc = self.backend.open_document(str(self.copy), False, {})
        self.copy.write_bytes(b"new file content")
        with self.assertRaises(CadError):
            self.backend.snapshot(desc)
        self.assertFalse(self.owner.closed)

    def test_focus_change_after_open_cancels_and_closes_the_owned_copy(self):
        self.idle()
        desc = self.backend.open_document(str(self.copy), False, {})
        self.port.foreground = lambda: 453
        with self.assertRaises(CadError) as ctx:
            self.backend.snapshot(desc)
        self.assertEqual(ctx.exception.code, "kompas_busy")
        self.assertTrue(self.hidden.closed)
        self.assertFalse(self.owner.closed)

    def test_passive_attestation_reads_existing_source_without_open_close_or_foreground_dependency(self):
        source = Path(self.owner.PathName)
        source.write_bytes(self.copy.read_bytes())
        frames = {"main_part":{"native_view":"main","origin":[0, 3]}}
        meta = {"read_existing_saved": str(source.resolve()), "logical_views":frames}
        desc = self.backend.open_document(str(self.copy), False, meta)
        self.assertEqual(desc["path"], str(self.copy.resolve()))
        self.assertEqual(desc["logical_views"], frames)
        self.assertEqual(desc["observed_path"], str(source.resolve()))
        self.port.foreground = lambda: 999
        self.assertTrue(self.backend.snapshot(desc)["complete"])
        self.backend.close()
        self.assertEqual(self.operations, [])
        self.assertFalse(self.owner.closed)

    def test_equal_disk_files_do_not_certify_the_objects_in_owner_memory(self):
        source = Path(self.owner.PathName)
        source.write_bytes(self.copy.read_bytes())
        self.owner.view.Circles.append(Obj(Reference=13, DrawingObjectType=2, DrawingObjectParamType=-7,
                                           Style=1, LayerNumber=0, Xc=2., Yc=3., Radius=99.))
        desc = self.backend.open_document(str(self.copy), False, {"read_existing_saved":str(source.resolve())})
        snap = self.backend.snapshot(desc)
        self.assertEqual(snap["objects"]["13"]["properties"]["radius"], 99.)
        for out in (desc, snap):
            self.assertTrue(out["disk_sha256_matches_snapshot"])
            self.assertEqual(out["binding_to_saved_bytes"], "not_proven")
            self.assertEqual(out["source"], "kompas_open_document_api7")
        self.assertNotIn("sha256", snap)

    def test_passive_attestation_declines_mismatched_or_unsaved_drawing(self):
        source = Path(self.owner.PathName)
        meta = {"read_existing_saved": str(source.resolve())}
        with self.assertRaises(CadError) as mismatched:
            self.backend.open_document(str(self.copy), False, meta)
        self.assertEqual(mismatched.exception.code, "snapshot_changed")
        source.write_bytes(self.copy.read_bytes())
        self.owner.Changed = True
        with self.assertRaises(CadError) as changed:
            self.backend.open_document(str(self.copy), False, meta)
        self.assertEqual(changed.exception.code, "source_modified")
        self.assertFalse(self.operations)
        self.assertFalse(self.owner.closed)

    def test_passive_read_stops_if_owner_modifies_the_open_document(self):
        source = Path(self.owner.PathName)
        source.write_bytes(self.copy.read_bytes())
        desc = self.backend.open_document(str(self.copy), False,
                                          {"read_existing_saved":str(source.resolve())})
        self.owner.Changed = True
        with self.assertRaises(CadError) as changed:
            self.backend.snapshot(desc)
        self.assertEqual(changed.exception.code, "source_modified")
        self.backend.close()
        self.assertFalse(self.owner.closed)
        self.assertFalse(self.operations)

    def test_hidden_open_cannot_interrupt_a_nonmodal_drawing_command(self):
        # verify() succeeds, as it would for an enabled window during a line command.
        self.port.verify()
        with self.assertRaises(CadError) as ctx:
            self.backend.open_document(str(self.copy), False, {})
        self.assertEqual(ctx.exception.code, "kompas_busy")
        self.assertEqual(ctx.exception.details["reason_code"], "open_documents")
        self.assertFalse(self.operations)
        self.assertFalse(self.owner.closed)
