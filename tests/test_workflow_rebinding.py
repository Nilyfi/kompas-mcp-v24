import unittest

from kompas_mcp24.workflow_observations import rebind


def row(properties):
    return {"view": "main", "properties": properties}


def known(ref, properties, parents=()):
    return {"status": "verified", "ref": ref, "object": row(properties), "op": {"depends_on": list(parents)}}


class RebindingTests(unittest.TestCase):
    def test_dependencies_are_rebound_before_child_even_in_reverse_journal_order(self):
        circle = {"native_type": "circle", "center": [0, 0], "radius": 2}
        mark = {"native_type": "center_mark", "axes": ["horizontal"], "target": "old-circle"}
        old = {"axes": known("old-mark", mark, ["wire"]), "wire": known("old-circle", circle)}
        new = {"complete": True, "objects": {"new-mark": row({**mark, "target": "new-circle"}),
                                              "new-circle": row(circle)}}
        result = rebind(old, new)
        self.assertEqual(list(result), ["wire", "axes"])
        self.assertEqual((result["wire"]["ref"], result["axes"]["ref"]), ("new-circle", "new-mark"))

    def test_reopened_annotation_requires_its_rebound_support_even_if_old_number_is_reused(self):
        line = {"native_type": "line", "start": [1, 2], "end": [3, 4]}
        for annotation in (lambda r: {"native_type": "datum_base", "base_ref": r},
                           lambda r: {"native_type": "leader", "branch_base_refs": [r, None]},
                           lambda r: {"native_type": "tolerance", "branches": [{"base_ref": r}]}):
            old = {"D": known("11", annotation("10")), "L": known("10", line)}
            old["D"]["object"]["stable_id"] = "88"
            new = {"complete": True, "objects": {"21": row(line), "10": row({**line, "end": [3, 5]}),
                    "22": {**row(annotation("21")), "stable_id": "88"}}}
            self.assertEqual(rebind(old, new)["D"]["ref"], "22")
            new["objects"]["22"]["properties"] = annotation("10")
            self.assertIsNone(rebind(old, new)["D"]["ref"])
            del old["L"]
            self.assertEqual(rebind(old, new)["D"]["status"], "blocked_dependency")

    def test_an_unresolved_foreign_ref_with_same_text_cannot_rebind_hatch(self):
        hatch = {"native_type": "hatch", "outer": ["old-ref"], "islands": [], "spacing_mm": 1}
        result = rebind({"fill": known("old-fill", hatch)},
                        {"complete": True, "objects": {"new-fill": row(hatch), "old-ref": row({"native_type": "arc"})}})
        self.assertIsNone(result["fill"]["ref"])
        self.assertEqual(result["fill"]["status"], "blocked_dependency")
