"""Real MCP client, real stdio transport, temporary synthetic documents only."""
import base64
import json
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

BASE = Path(__file__).resolve().parents[1]
SECTION = json.loads((BASE / "examples" / "section.json").read_text(encoding="utf-8"))
GUARD = """import os,sys
from pathlib import Path
class OfflineGuard:
    def find_spec(self, name, path=None, target=None):
        if name in ('win32com.client','kompas_mcp24.native'):
            Path(os.environ['CAD_TEST_GUARD']).write_text(name)
            raise RuntimeError('Live adapter import during an offline MCP test')
sys.meta_path.insert(0, OfflineGuard())
"""


class StdioTests(unittest.IsolatedAsyncioTestCase):
    async def test_saved_file_inspection_never_connects_to_cad(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            workspace=root/"copies"
            workspace.mkdir()
            with zipfile.ZipFile(workspace/"fixture.cdw","w") as f:
                f.writestr("FileInfo","AppName=КОМПАС-3D v24\nAppVersion=KOMPAS_24.0".encode("utf-16"))
            (root/"sitecustomize.py").write_text(
                GUARD.replace("('win32com.client','kompas_mcp24.native')","('win32com.client',)"),encoding="utf-8")
            trigger=root/"cad-connection-attempt"
            proc=StdioServerParameters(command=sys.executable,args=["-m","kompas_mcp24","--backend","inspect",
                "--workspace",str(workspace),"--state-dir",str(root/"journal")],cwd=str(BASE),
                env={"PYTHONPATH":str(root)+os.pathsep+str(BASE),"CAD_TEST_GUARD":str(trigger)})
            async with stdio_client(proc) as (r,w), ClientSession(r,w) as client:
                await client.initialize()
                reply=await client.call_tool("cad_document",{"action":"saved","path":"fixture.cdw"})
                self.assertFalse(reply.isError,reply.content)
                self.assertEqual(reply.structuredContent["source"],"saved_container")
                self.assertEqual(reply.structuredContent["mode"],"inspect")
                denied=await client.call_tool("cad_document",{"action":"create","path":"x.cdw"})
                self.assertTrue(denied.isError)
            self.assertFalse(trigger.exists())

    async def test_public_tools_and_entire_section_example(self):
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            guard = temp / "guard"
            guard.mkdir()
            (guard / "sitecustomize.py").write_text(GUARD, encoding="utf-8")
            trigger = temp / "unsafe-import.txt"
            # Starting the default mode must never import the COM backend.
            proc = StdioServerParameters(command=sys.executable, args=[
                "-m","kompas_mcp24","--state-dir",str(temp/"state"),"--workspace",str(temp/"drawings")],
                cwd=str(BASE), env={"PYTHONPATH":str(guard)+os.pathsep+str(BASE),
                                  "PYTHONIOENCODING":"utf-8", "CAD_TEST_GUARD":str(trigger)})
            async with stdio_client(proc) as (reader,writer), ClientSession(reader,writer) as client:
                from kompas_mcp24 import __version__
                hello = await client.initialize()
                self.assertEqual(hello.serverInfo.version, __version__)
                self.assertEqual({t.name for t in (await client.list_tools()).tools},
                    {"cad_commands","cad_command","cad_navigate","cad_document","cad_plan","cad_apply","cad_edit",
                     "cad_layout","cad_ui_command","cad_resume","cad_inspect","cad_checkpoint"})

                async def invoke(name, **args):
                    result = await client.call_tool(name, args)
                    self.assertFalse(result.isError, str(result.content)[:1500])
                    self.assertEqual(result.structuredContent["mode"],"offline")
                    return result.structuredContent

                page = await invoke("cad_commands", action="list", section="mcp")
                self.assertEqual((page["offset"], page["limit"]), (0, 20))
                nav = await invoke("cad_navigate", task="заштриховать местный разрез")
                self.assertEqual(nav["cards"][0]["operation"],"hatch")
                card = await invoke("cad_commands", action="describe", tool_id="remote_element")
                self.assertEqual(card["execution"][0]["example"]["op"], "remote_element")
                self.assertFalse(card["execution"][0]["available"])
                doc = await invoke("cad_document", action="create", path="пример.cad24.json",
                                   metadata={"views":{"section":{"origin":[0,0],"scale":1,"angle_deg":0}}})
                key = doc["document_id"]
                plan = await invoke("cad_plan",document_id=key,payload=SECTION)
                args = dict(document_id=key,plan_id=plan["plan_id"],expected_revision=plan["revision"],
                            idempotency_key="disk-first")
                applied = await invoke("cad_apply",**args)
                self.assertEqual(applied["status"],"verified",applied)
                repeat = await invoke("cad_apply",**args)
                self.assertEqual(repeat["status"],"verified",repeat)
                result = await client.call_tool("cad_inspect",{"document_id":key,"targets":["disk","disk.fill"],
                                              "region":{"view":"section","bounds":[-3,-3,3,3]}})
                self.assertFalse(result.isError, str(result.content)[:400])
                images = [p for p in result.content if p.type=="image"]
                self.assertEqual(len(images),1)
                self.assertTrue(base64.b64decode(images[0].data).startswith(b"\x89PNG"))
                short = await invoke("cad_inspect", document_id=key, summary=True)
                self.assertEqual(short["revision"], applied["revision"])
                self.assertNotIn("scope_objects", short)
                self.assertEqual(short["object_count"], 3)
                self.assertEqual(short["scope_index"]["section"]["hatch"], [short["objects"]["disk.fill"]["ref"]])
                self.assertTrue(short["selection_complete"])
                destination = temp / "drawings" / "контроль.cad24.json"
                await invoke("cad_checkpoint",document_id=key,destination=str(destination),expected_revision=applied["revision"])
                self.assertTrue(destination.is_file())
                self.assertTrue(Path(str(destination)+".manifest.json").is_file())
                reopened = await invoke("cad_document", action="open", path=str(destination))
                inspection = await invoke("cad_inspect", document_id=reopened["document_id"], targets=["disk"])
                self.assertEqual(inspection["objects"]["disk"]["verification"]["status"], "verified")
                plan_ui = await invoke("cad_plan", document_id=key,
                                       payload={"view":"section", "frame":"view_mm",
                                                "operations":[{"id":"edge","op":"line","start":[3,0],"end":[4,0]}]},
                                       policy={"writers":["ui"],"readers":["api","ui_properties"]})
                pending = await invoke("cad_apply",document_id=key,plan_id=plan_ui["plan_id"],
                                       expected_revision=plan_ui["revision"],idempotency_key="ui-line")
                self.assertEqual(pending["status"],"ui_required")
                self.assertIn("command_name",pending["step"])
                receipt = {k:pending["step"][k] for k in ("document_id","instance","view")}
                receipt.update(object_ref="offline-ui-edge",phase="post_selection",observations=[])
                finished = await invoke("cad_resume",token=pending["token"],receipt=receipt)
                self.assertEqual(finished["status"],"verified", finished)
                stale_token = await client.call_tool("cad_resume",{"token":pending["token"],"receipt":receipt})
                self.assertTrue(stale_token.isError)
                invalid = await client.call_tool("cad_document",{"action":"open","path":"защищённый.cdw"})
                self.assertTrue(invalid.isError)
            self.assertFalse(trigger.exists())
