"""End-to-end checks of semantic defects from the design, in synthetic documents."""
import json
import tempfile
import unittest
from pathlib import Path

from kompas_mcp24.simulator import SimulatorBackend
from kompas_mcp24.workflow import Workflow


class DraftingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.backend = SimulatorBackend(root/"drawings")
        self.flow = Workflow(root/"state", self.backend)
        self.doc = self.flow.document("create","fixture.cad24.json")
        self.key = self.doc["document_id"]

    def run_ops(self, ops):
        plan = self.flow.plan(self.key,{"view":"main","frame":"view_mm","operations":ops})
        self.assertEqual(plan["status"], "ready", plan.get("issues"))
        result = self.flow.apply(self.key,plan["plan_id"],plan["revision"],"run")
        self.assertEqual(result["status"], "verified", result)
        return result

    def test_wrong_arc_branch_and_filled_grooves_lose_verification(self):
        ops = [
            {"id":"body","op":"circle","center":[0,0],"radius":8},
            {"id":"left","op":"circle","center":[-3,0],"radius":1.5},
            {"id":"right","op":"circle","center":[3,0],"radius":1.5},
            {"id":"nose","op":"arc","start":[0,1],"through":[-1,0],"end":[0,-1]},
            {"id":"metal","op":"hatch","outer":["body"],"islands":[["left"],["right"]],
             "angle_deg":45,"spacing_mm":1.25,"seed":[0,4],
             "probes":[{"id":"left_groove","point":[-3,0],"filled":False},
                       {"id":"right_groove","point":[3,0],"filled":False},
                       {"id":"metal","point":[0,4],"filled":True}]}]
        self.run_ops(ops)
        path = Path(self.doc["path"])
        data = json.loads(path.read_text(encoding="utf-8"))
        for ent in data["entities"].values():
            if ent["kind"] == "arc":
                ent["geometry"]["point_on_arc"]=[1,0]
            if ent["kind"] == "hatch":
                ent["geometry"]["islands"].pop()
        path.write_text(json.dumps(data),encoding="utf-8")
        after=self.flow.inspect(self.key,["metal","nose"])
        for key,prop in [("metal","material_probes"),("nose","through")]:
            verify=after["objects"][key]["verification"]
            self.assertEqual(verify["properties"][prop]["status"], "mismatch", verify)

    def test_leader_tip_target_and_native_dimensions(self):
        self.run_ops([
            {"id":"part","op":"circle","center":[0,0],"radius":3},
            {"id":"edge","op":"line","start":[0,0],"end":[8,6]},
            {"id":"break","op":"spline","points":[[-2,2],[-1,1],[0,1]],"style":"Для линии обрыва"},
            {"id":"pos","op":"position_leader","target":"part","tip":[1,1],"shelf":[6,5],"text":"4"},
            {"id":"width","op":"dimension","kind":"linear","start":[0,0],"end":[8,6],
             "orientation":"horizontal","position":[4,9]},
            {"id":"dia","op":"dimension","kind":"diametral","target":"part","position":[5,5]}])
        results=self.flow.inspect(self.key)["objects"]
        values=results["pos"]["verification"]["properties"]
        self.assertEqual(values["tip_in_target"]["status"],"verified")
        self.assertEqual(results["width"]["verification"]["properties"]["nominal_value"]["expected"],8)
        self.assertEqual(results["dia"]["verification"]["properties"]["nominal_value"]["expected"],6)
