"""Batch creation through the real workflow, STA and a strictly in-memory KOMPAS port."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_native_shared as native_fixture
from test_native import Entity, ObjectsOfType
from test_workflow import circle
from kompas_mcp24 import native_drawing
from kompas_mcp24.common import CadError
from kompas_mcp24.workflow import Workflow


class FixtureContour(Entity):
    def __init__(self, collection, ref):
        super().__init__(collection, 26, ref)
        self.parts = []

    @property
    def Count(self):
        return len(self.parts)

    def AddSegment(self, code):
        part = SimpleNamespace(SegmentType=code)
        self.parts.append(part)
        return part

    def Segment(self, index):
        return self.parts[index]


class FixtureContours(ObjectsOfType):
    def Add(self):
        self.view.next_ref += 1
        return FixtureContour(self, self.view.next_ref)


def install_contours(view):
    view.DrawingContours = view.collections["DrawingContours"] = FixtureContours(view, 26)


def contour(name, y, count):
    return {"id": name, "op": "contour", "segments": [
        {"kind": "line", "start": [x, y], "end": [x + 1, y]} for x in range(count)]}


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.fixture = native_fixture.SharedTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.backend = self.fixture.backend
        self.flow = Workflow(self.fixture.root / "batch-journal", self.backend)
        self.doc = self.flow.document("create", "batch.cdw")
        self.view = self.fixture.docs.issued[0].view
        install_contours(self.view)

    def plan(self, *ops, doc=None, policy=None, key="batch-key"):
        doc_id = (doc or self.doc)["document_id"]
        result = self.flow.plan(doc_id, {"view": "main", "frame": "view_mm", "operations": list(ops)},
                                policy, summary=True)
        self.assertEqual(result["operation_count"], len(ops))
        return doc_id, result["plan_id"], result["revision"], key

    def batch(self, *args):
        return self.flow.apply(*args, batch=True)

    def test_only_two_inventories_verify_geometry_replay_and_normal_inspection(self):
        args = self.plan(*(contour(f"c{i}", i, 4) for i in range(24)))
        with patch.object(self.view, "Objects", wraps=self.view.Objects) as inventories:
            result = self.batch(*args)
            self.assertEqual(inventories.call_count, 2)
        self.assertEqual(result["counts"], {"verified": 24})
        self.assertEqual(result["returned_ref_count"], 24)
        with patch.object(self.backend, "create_batch_checked", side_effect=AssertionError("duplicate write")):
            self.assertEqual(self.batch(*args), result)
            with self.assertRaisesRegex(CadError, "другим запросом"):
                self.flow.apply(*args)
            other = self.plan(contour("c1", 1, 4), key="other-key")
            with self.assertRaisesRegex(CadError, "уже связано"):
                self.batch(*other)
        report = self.flow.inspect(self.doc["document_id"], targets=["c1"])
        self.assertEqual(report["objects"]["c1"]["properties"]["segments"][2]["end"], [3, 1])
        self.assertEqual(report["objects"]["c1"]["verification"]["properties"]["segments"]["status"], "verified")

    def test_readback_compares_every_segment_and_uses_actual_saved_geometry(self):
        args = self.plan(contour("c", 1, 4), circle("r"))
        update = FixtureContour.Update
        def rounded_by_cad(obj):
            obj.parts[2].X2 -= 0.25
            return update(obj)
        with patch.object(FixtureContour, "Update", rounded_by_cad):
            result = self.batch(*args)
        self.assertEqual(result["counts"], {"mismatch": 1, "verified": 1})
        self.assertEqual(result["operations"][0]["write_status"], "applied")
        self.assertEqual(result["operations"][0]["property_status"], {"segments": "mismatch"})
        report = self.flow.inspect(self.doc["document_id"])
        self.assertEqual(report["objects"]["c"]["properties"]["segments"][2]["end"], [2.75, 1.0])

    def test_wrong_revision_and_native_drift_cannot_write(self):
        args = self.plan(circle())
        with self.assertRaises(CadError) as err:
            self.batch(args[0], args[1], "wrong", args[3])
        self.assertEqual(err.exception.code, "stale_revision")
        native_drawing.put_entity(self.fixture.port, self.view,
                                  {"op": "circle", "params": {"center": [2,3], "radius": 4}}, {})
        result = self.batch(*args)
        self.assertEqual(result["counts"], {"not_applied": 1})
        self.assertEqual(result["writer_error"]["error"], "stale_revision")
        self.assertEqual(self.view.ObjectCount, 1)

    def test_rejects_attached_documents_dependencies_and_restricted_channels(self):
        attached = self.flow.document("attach", str(self.fixture.path_a))
        for args, code in ((self.plan(circle(), doc=attached), "batch_unavailable"),
                           (self.plan(circle("a"), circle("b", depends_on=("a",))), "batch_unsupported"),
                           (self.plan(circle(), policy={"writers": ["ui"], "readers": ["api"]}), "batch_unavailable")):
            with self.subTest(code=code), self.assertRaises(CadError) as err:
                self.batch(*args)
            self.assertEqual(err.exception.code, code)
        self.assertEqual((self.view.ObjectCount, self.fixture.a.view.ObjectCount), (0, 0))

    def test_pause_between_adds_records_prefix_and_unstarted_suffix(self):
        args = self.plan(circle("a"), circle("b"), circle("c"))
        write = native_drawing.put_entity
        def pause(*args, **kwargs):
            ref = write(*args, **kwargs)
            self.flow.control.pause()
            return ref
        with patch.object(native_drawing, "put_entity", side_effect=pause):
            result = self.batch(*args)
        self.assertEqual(result["writer_error"]["error"], "shared_paused")
        self.assertEqual(result["counts"], {"verified": 1, "not_applied": 2})
        self.flow.control.resume()
        self.assertEqual(self.batch(*args), result)
        self.assertEqual(self.view.ObjectCount, 1)
        suffix = self.plan(circle("b"), circle("c"), key="remaining")
        self.assertEqual(self.batch(*suffix)["counts"], {"verified": 2})

    def test_lost_readback_keeps_receipt_and_reconciles_without_rewriting(self):
        args = self.plan(circle("a"), circle("b"))
        with patch.object(self.backend, "snapshot", side_effect=CadError("scope_unobservable", "fixture")):
            pending = self.batch(*args)
        self.assertTrue(pending["readback_pending"])
        self.flow = Workflow(self.fixture.root / "batch-journal", self.backend)
        with patch.object(self.backend, "create_batch_checked", side_effect=AssertionError("duplicate write")):
            result = self.batch(*args)
        self.assertEqual(result["counts"], {"verified": 2})
        self.assertEqual(self.view.ObjectCount, 2)

    def test_crash_before_receipt_keeps_additions_unattributed(self):
        args = self.plan(circle("a"), circle("b"))
        write = self.backend.create_batch_checked
        def crash(*args):
            write(*args)
            raise KeyboardInterrupt
        with patch.object(self.backend, "create_batch_checked", side_effect=crash), self.assertRaises(KeyboardInterrupt):
            self.batch(*args)
        with patch.object(self.backend, "create_batch_checked", side_effect=AssertionError("duplicate write")):
            result = self.batch(*args)
            self.assertEqual(result["counts"], {"unknown": 2})
            self.assertEqual(len(result["unexpected_delta"]["added"]), 2)
            repeat = self.batch(*args)
        self.assertEqual(repeat, result)
        self.assertEqual(self.view.ObjectCount, 2)

    def test_each_native_collection_is_acquired_once_per_view_cache(self):
        provider = SimpleNamespace(lookups=0)
        class View:
            @property
            def Circles(self):
                provider.lookups += 1
                return object()
        port = SimpleNamespace(cast=lambda view, interface: view)
        view = View()
        cache = {}
        first = native_drawing.creation_collection(port, view, "IDrawingContainer", "Circles", cache)
        second = native_drawing.creation_collection(port, view, "IDrawingContainer", "Circles", cache)
        self.assertIs(first, second)
        self.assertEqual(provider.lookups, 1)
