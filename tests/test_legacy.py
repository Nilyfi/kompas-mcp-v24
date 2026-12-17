import unittest

from kompas_mcp24.common import CadError
from kompas_mcp24.planning import compile_plan


def read(source, bindings=None):
    meta = {"views": {"main": {"origin": [10, 0], "scale": 2, "angle_deg": 0}}}
    caps = {op: {"writers":["api"], "readers": {p: ["api"] for p in fields}} for op, fields in {
        "line": ["native_type","start","end","style"],
        "circle": ["native_type","center","radius","style"],
        "arc": ["native_type","center","radius","start","through","end","style"],
        "position_leader": ["native_type","tip","shelf","text"],
    }.items()}
    return compile_plan({"legacy":source, "bindings": bindings or {}}, meta, caps)


class LegacyTests(unittest.TestCase):
    def setUp(self):
        self.bind = {"main": {"view":"main","frame":"sheet_mm"}}
        self.source = {"source_revision":"r1", "main":{
            "circles":[{"id":"wire","center":[14,4],"radius":4}],
            "axes":[[[10,0],[12,0]]],
        }}

    def test_bound_sections_keep_revision_and_source_indices(self):
        self.source["views"] = {"small":{"thin":[{"id":"t","points":[[0,0],[1,1]]}]}}
        self.source["annotate"] = {"positions":[{"id":"p","tip":[0,0],"shelf":[4,1],"text":"7"}]}
        self.bind.update({s:{"view":"main","frame":"view_mm"} for s in ["small","annotate"]})
        plan = read(self.source, self.bind)
        ops = {o["id"]: o for o in plan["operations"]}
        self.assertEqual(ops["wire"]["params"]["center"], [2,2])
        self.assertEqual(ops["wire"]["params"]["radius"], 2)
        self.assertEqual(ops["wire"]["provenance"]["source_revision"], "r1")
        self.assertEqual(ops["t"]["params"]["style"], "Тонкая")
        self.assertEqual(ops["p"]["params"]["text"], "7")
        axes = next(o for o in ops.values() if o["params"].get("style") == "Осевая")
        self.assertEqual(axes["params"]["end"], [1,0])

    def test_requires_unambiguous_binding_and_geometry(self):
        with self.assertRaises(CadError):
            read(self.source)
        self.source["main"]["paths"] = [{"id":"arc-like","points":[[0,0],[1,1],[2,0]]}]
        with self.assertRaises(CadError):
            read(self.source, self.bind)
        self.source["main"]["paths"][0]["geometry"] = "segments"
        ops = read(self.source, self.bind)["operations"]
        self.assertEqual(len([o for o in ops if o["id"].startswith("arc-like.")]), 2)

    def test_revision_bound_correction_replaces_old_geometry_before_inference(self):
        source = {"source_revision":"r1","main":{"paths":[{"id":"nose","points":[[1,0],[0,1],[-1,0]]}]},
                  "corrections":[{"base_revision":"r1","source_revision":"r2","binding":"main",
                                  "replaces":["nose"], "operations":[{"id":"nose","op":"arc",
                                  "start":[1,0],"through":[0,1],"end":[-1,0]}]}]}
        p = read(source, self.bind)
        self.assertEqual(len(p["operations"]), 1)
        self.assertEqual(p["operations"][0]["op"], "arc")
        self.assertEqual(p["operations"][0]["provenance"]["source_revision"], "r2")
        source["corrections"][0]["base_revision"] = "elsewhere"
        with self.assertRaises(CadError) as ctx:
            read(source, self.bind)
        self.assertEqual(ctx.exception.code, "revision_conflict")

    def test_unknown_legacy_fields_or_guessing_style_fails(self):
        self.source["main"]["circles"][0]["style"] = 1
        with self.assertRaises(CadError):
            read(self.source, self.bind)
        del self.source["main"]["circles"][0]["style"]
        self.source["main"]["undocumented"] = []
        with self.assertRaises(CadError):
            read(self.source, self.bind)

    def test_raw_main_views_with_metadata_bindings_and_circle_arrays(self):
        raw = {"main":{"circles":[[2,0,1], [[4,0],0.5]]},
               "views":{"A":{"axes":[[[0,0],[2,0]]]}}}
        transform = {"origin":[0,0], "scale":1, "angle_deg":0}
        binding = {"view":"model", "frame":"view_mm"}
        metadata = {"views":{"model":transform}, "bindings":{"main":binding,"A":binding}}
        plan = compile_plan(raw,metadata,{})
        self.assertEqual([o["params"].get("radius") for o in plan["operations"][:2]], [1,0.5])
        self.assertEqual(plan["operations"][2]["params"]["style"], "Осевая")
        self.assertTrue(plan["source_revision"].startswith("sha256:"))
