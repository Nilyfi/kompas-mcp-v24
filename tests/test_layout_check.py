import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from kompas_mcp24.common import CadError
from kompas_mcp24.workflow import Workflow

from test_workflow import FixtureBackend


class LayoutBackend(FixtureBackend):
    def __init__(self):
        super().__init__()
        self.bounds_reads = []
        self.boxes = {}
        self.on_read = None

    def snapshot_ui(self, doc):
        result = super().snapshot_ui(doc)
        result["views"] = {
            "main": {"origin": [0, 0], "scale": 1, "angle_deg": 0, "native_view": 0},
            "detail": {"origin": [100, 50], "scale": 2, "angle_deg": 90, "native_view": 1},
        }
        result["sheets"] = [{"number": 1, "layout": {"paper_mm": [210, 297]}}]
        return result

    def read_bounds(self, doc, refs_by_view):
        self.bounds_reads.append(refs_by_view)
        if self.on_read:
            self.on_read()
        return {"boxes": self.boxes, "view_refs": {"main": "101", "detail": "102"}}


class LayoutTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.backend = LayoutBackend()
        self.flow = Workflow(root / "state", self.backend)
        self.path = str(root / "layout.cdw")
        self.backend.docs[self.path] = {
            "11": {"view": "detail", "properties": {"native_type": "text"}},
            "12": {"view": "main", "properties": {"native_type": "line"}},
            "13": {"view": "detail", "properties": {"native_type": "circle"}},
            "14": {"view": "main", "properties": {"native_type": "line"}},
            "15": {"view": "main", "properties": {"native_type": "unknown"}},
            "16": {"view": "main", "properties": {"native_type": "coordinate_system_origin"}},
        }
        self.backend.boxes = {
            "11": [90, 52, 96, 64],
            "12": [80, 62, 94, 62],
            "13": [97, 65, 98, 66],
            "14": [105, 55, 105, 63],
        }
        self.doc = self.flow.document("open", self.path)
        self.document_id = self.doc["document_id"]

    def layout(self, object_refs=("11",), **kwargs):
        return self.flow.layout(document_id=self.document_id, object_refs=list(object_refs), **kwargs)

    def test_cross_view_bounds_zero_height_and_uncapped_counts(self):
        result = self.layout(expected_revision=self.doc["revision"], max_neighbors=1)
        self.assertEqual(result["revision"], self.doc["revision"])
        self.assertEqual(result["inventory_complete"], True)
        target = result["targets"]["11"]
        self.assertEqual(target["sheet_mm"], [90, 52, 96, 64])
        for value, expected in zip(target["view_mm"], [1, 2, 7, 5]):
            self.assertAlmostEqual(value, expected)
        self.assertEqual(target["view_ref"], "102")
        self.assertEqual(target["region"]["view"], "detail")
        self.assertLess(target["region"]["bounds"][0], 1)
        self.assertGreater(target["region"]["bounds"][3], 5)
        self.assertEqual([n["object_ref"] for n in target["neighbors"]], ["12"])
        self.assertEqual(target["neighbors"][0]["gap_mm"], 0)
        self.assertEqual(target["neighbors"][0]["relation"], "intersects")
        self.assertEqual(target["neighbors"][0]["sheet_mm"], [80, 62, 94, 62])
        self.assertEqual(target["neighbor_stats"], {
            "candidates": 4, "bounds_read": 3, "bounds_unavailable": 1,
            "intersections": 1, "nearby": 1, "matching": 2, "returned": 1, "omitted": 1,
        })
        self.assertEqual(self.backend.bounds_reads, [{"detail": ["11", "13"], "main": ["12", "14", "15"]}])

    def test_diagonal_gap_and_other_selection_as_neighbor(self):
        target = self.layout(("11", "13"))["targets"]["11"]
        self.assertEqual(target["neighbors"][1]["object_ref"], "13")
        self.assertAlmostEqual(target["neighbors"][1]["gap_mm"], 2 ** 0.5)
        self.assertEqual(target["neighbors"][1]["relation"], "nearby")
        self.assertEqual(self.layout(clearance_mm=1)["targets"]["11"]["neighbor_stats"]["matching"], 1)

    def test_region_falls_back_to_sheet_axes_near_paper_edge(self):
        self.backend.boxes["11"] = [0, 0, 2, 1]
        # 45 degrees expands the local AABB back across the paper edge.
        original = self.backend.snapshot_ui

        def snapshot(doc):
            result = original(doc)
            result["views"]["detail"]["angle_deg"] = 45
            return result

        self.backend.snapshot_ui = snapshot
        region = self.layout()["targets"]["11"]["region"]
        self.assertEqual(region, {"view": "main", "bounds": [0, 0, 7, 6]})

    def test_missing_target_box_and_incomplete_inventory_are_explicit(self):
        self.backend.complete = False
        result = self.layout(("15",))
        self.assertFalse(result["inventory_complete"])
        self.assertEqual(result["targets"]["15"]["status"], "bounds_unavailable")
        self.assertIsNone(result["targets"]["15"]["sheet_mm"])
        self.assertIsNone(result["targets"]["15"]["region"])

    def test_normal_inspection_and_stale_or_unknown_request_skip_bounds(self):
        self.flow.inspect(self.document_id)
        for refs, kwargs, code in ((("11",), {"expected_revision": "old"}, "stale_revision"),
                                   (("404",), {}, "unknown_object_ref"),
                                   (("11", "11"), {}, "invalid_argument"),
                                   (("11",), {"clearance_mm": float("inf")}, "invalid_argument"),
                                   (("11",), {"max_neighbors": True}, "invalid_argument")):
            with self.subTest(refs=refs, kwargs=kwargs), self.assertRaises(CadError) as exc:
                self.layout(refs, **kwargs)
            self.assertEqual(exc.exception.code, code)
        self.assertEqual(self.backend.bounds_reads, [])

    def test_concurrent_change_rejects_sample_even_without_expected_revision(self):
        self.backend.on_read = lambda: self.backend.docs[self.path].pop("14")
        with self.assertRaises(CadError) as exc:
            self.layout()
        self.assertEqual(exc.exception.code, "stale_revision")
        self.assertNotEqual(exc.exception.details["revision"], self.doc["revision"])

    def test_zero_return_limit_does_not_hide_match_counts(self):
        target = self.layout(max_neighbors=0)["targets"]["11"]
        self.assertEqual(target["neighbors"], [])
        self.assertEqual(target["neighbor_stats"]["matching"], 2)
        self.assertEqual(target["neighbor_stats"]["omitted"], 2)

    def test_policy_without_api_and_unknown_sheet_never_measure(self):
        ui_only = self.flow.document("open", self.path, metadata={"ui_only": True})
        with self.assertRaises(CadError) as exc:
            self.flow.layout(ui_only["document_id"], ["11"])
        self.assertEqual(exc.exception.code, "layout_unavailable")
        other_path = str(Path(self.path).with_name("two-sheets.cdw"))
        self.backend.docs[other_path] = self.backend.docs[self.path]
        snapshot = self.backend.snapshot_ui

        def two_sheets(doc):
            result = snapshot(doc)
            result["sheets"].append({"number": 2})
            return result

        self.backend.snapshot_ui = two_sheets
        multi = self.flow.document("open", other_path)
        with self.assertRaises(CadError) as exc:
            self.flow.layout(multi["document_id"], ["11"])
        self.assertEqual(exc.exception.code, "layout_unavailable")
        self.assertEqual(self.backend.bounds_reads, [])


if __name__ == "__main__":
    unittest.main()
