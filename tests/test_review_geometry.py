import io
import tempfile
import unittest
from pathlib import Path

from PIL import Image
from kompas_mcp24.common import CadError
from kompas_mcp24.evidence import evaluate
from kompas_mcp24.geometry import material_at
from kompas_mcp24.planning import compile_plan
from kompas_mcp24.preview import render_simulation
from kompas_mcp24.simulator import SimulatorBackend
from kompas_mcp24.workflow import Workflow
from kompas_mcp24.workflow_observations import report_relations


def meta():
    return {"mode":"offline", "views":{"main":{"origin":[0,0],"angle_deg":0,"scale":1}},
            "sheets":[{"number":1,"name":"Лист 1"}]}


def compile_ops(ops, data=None, **kwargs):
    return compile_plan({"view":"main","frame":"view_mm","operations":ops, **kwargs},
                        meta() if data is None else data, SimulatorBackend(Path(".")).capabilities())


class SheetAndGeometryTests(unittest.TestCase):
    def test_plan_resolves_sheet_and_rejects_unsupported_targets(self):
        ops=[{"id":"edge","op":"line","start":[0,0],"end":[2,1]}]
        for wrong in (9,"Missing",0,True):
            with self.subTest(sheet=wrong), self.assertRaises(CadError):
                compile_ops(ops,sheet=wrong)
        self.assertEqual(compile_ops(ops,sheet="Лист 1")["sheet"],1)
        multi={**meta(),"sheets":[{"number":1,"name":"A"},{"number":2,"name":"B"}]}
        with self.assertRaises(CadError):
            compile_ops(ops,data=multi,sheet=2)

    def test_sheet_change_invalidates_prepared_plan_even_using_current_revision(self):
        with tempfile.TemporaryDirectory() as temp:
            backend=SimulatorBackend(Path(temp)/"drawings")
            workflow=Workflow(Path(temp)/"db",backend)
            doc=workflow.document("create", "example.cad24.json")
            key=doc["document_id"]
            plan=workflow.plan(key, {"view":"main","frame":"view_mm","sheet":1,
                "operations":[{"id":"edge","op":"line","start":[0,0],"end":[2,1]}]})
            snapshot=backend.snapshot
            backend.snapshot=lambda desc:{**snapshot(desc),"sheets":[{"number":1},{"number":2}]}
            current=workflow.document("status",document_id=key)
            with self.assertRaises(CadError):
                workflow.apply(key,plan["plan_id"],current["revision"],"obsolete")
            self.assertFalse(workflow.inspect(key)["scope_objects"])

    def test_arc_and_chord_seed_must_lie_in_selected_circular_segment(self):
        arc={"id":"a","op":"arc","start":[1,0],"through":[0,1],"end":[-1,0]}
        chord={"id":"b","op":"line","start":[-1,0],"end":[1,0]}
        hatch={"id":"h","op":"hatch","outer":["a","b"],"islands":[],"angle_deg":45,"spacing_mm":1}
        for seed in ([100,100],[0,-0.5],[0,0],[0,1]):
            with self.subTest(seed=seed),self.assertRaises(CadError):
                compile_ops([arc,chord,{**hatch,"seed":seed}])
        self.assertEqual(compile_ops([arc,chord,{**hatch,"seed":[0,.5]}])["status"],"ready")

        # Between the same endpoints the larger sweep contains the centre.
        for through, at_centre, at_corner in (([-1,0], True, False), ([.7071067811865476,.7071067811865476], False, True)):
            for start, end in (([1,0],[0,1]), ([0,1],[1,0])):
                curve = {**arc, "start":start, "through":through, "end":end}
                closing = {**chord, "start":end, "end":start}
                for seed, filled in (([0,0], at_centre), ([.65,.65], at_corner)):
                    with self.subTest(through=through, start=start, seed=seed):
                        if filled:
                            self.assertEqual(compile_ops([curve,closing,{**hatch,"seed":seed}])["status"],"ready")
                        else:
                            with self.assertRaises(CadError):
                                compile_ops([curve,closing,{**hatch,"seed":seed}])

    def test_unknown_spline_seed_is_not_certified_by_ignoring_it(self):
        spline={"id":"s","op":"spline","points":[[0,0],[.5,.3],[1,0]]}
        line={"id":"b","op":"line","start":[1,0],"end":[0,0]}
        hatch={"id":"h","op":"hatch","outer":["s","b"],"seed":[100,100],"angle_deg":45,"spacing_mm":1}
        result=compile_ops([spline,line,hatch])
        self.assertEqual(result["status"],"blocked_unverifiable")
        self.assertIsNone(result["operations"][-1]["writer"])

    def test_nested_island_raster_agrees_with_material_at(self):
        objs={str(r):{"view":"main","properties":{"native_type":"circle","center":[0,0],"radius":r}} for r in (10,6,3)}
        objs["h"]={"view":"main","properties":{"native_type":"hatch","outer":["10"],
                          "islands":[["3"],["6"]],"angle_deg":45,"spacing_mm":0.4}}
        loops=[[objs[str(r)]["properties"]] for r in (10,6,3)]
        self.assertTrue(material_at([0,0],loops[0],loops[1:]))
        img=Image.open(io.BytesIO(render_simulation(objs,{"view":"main","bounds":[-12,-12,12,12]})))
        w,h=img.size
        self.assertGreater(len(img.crop((w//2-25,h//2-25,w//2+25,h//2+25)).getcolors()),1)
        self.assertEqual(len(img.crop((int(.7*w)-3,h//2-3,int(.7*w)+3,h//2+3)).getcolors()),1)

    def test_projection_uses_panel_resolution_and_view_scale(self):
        relation={"id":"axis","feature_id":"wall","expected_mm":2,"rule":"axial_distance",
                  "tolerance_mm":0.000001,"measurements":[
                    {"target":n,"property":"center","axis":[1,0],"origin":[0,0],"mm_per_native_unit":scale}
                    for n,scale in [("main",1),("top",2)]]}
        def fact(value, numeric_channel, target):
            row={"property":"center","observed":[value,0],"channel":numeric_channel,"evidence_ref":target,
                 "reselected":True,"field":"Центр","precision":.001 if numeric_channel=="ui_properties" else 0}
            return {"status":"verified","verification":evaluate({"center":[value,0]},["center"],[row],{"center":.002})}
        facts={n:fact(value,"ui_properties",n) for n,value in (("main",2),("top",1))}
        def check():return report_relations({},{"relations":[relation]},facts)["axis"]
        self.assertEqual(check()["status"],"partial")
        self.assertGreater(check()["measurements"][1]["uncertainty_mm"],check()["measurements"][0]["uncertainty_mm"])
        relation["tolerance_mm"]=.01
        self.assertEqual(check()["status"],"verified")
        facts["main"]=fact(20,"ui_properties","main")
        self.assertEqual(check()["status"],"mismatch")
