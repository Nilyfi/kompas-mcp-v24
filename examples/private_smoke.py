"""Opt-in Windows v24 smoke test. Creates a fresh workspace, never attaches to a user's session."""

import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def require(condition, data):
    if not condition:
        raise RuntimeError(str(data)[:1600])


async def run():
    root = Path(tempfile.mkdtemp(prefix="kompas-mcp24-private-"))
    print(root, flush=True)
    server = StdioServerParameters(command=sys.executable, args=[
        "-P", "-X", "utf8", "-m", "kompas_mcp24", "--backend", "shared", "--private",
        "--workspace", str(root), "--state-dir", str(root / "journal")], cwd=str(root))
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as session:
        hello = await session.initialize()
        print(hello.serverInfo.version)

        async def call(tool, **params):
            reply = await session.call_tool(tool, params)
            require(not reply.isError, reply.content)
            return reply.structuredContent

        async def reopen(doc, revision, path):
            saved = await call("cad_checkpoint", document_id=doc, expected_revision=revision, destination=path)
            require(hashlib.sha256((root / path).read_bytes()).hexdigest() == saved["sha256"], saved)
            opened = await call("cad_document", action="open", path=path)
            require(opened["document_id"] != doc, opened)
            result = await call("cad_inspect", document_id=opened["document_id"])
            require(result["scope_complete"] and result["inventory_complete"], result["warnings"])
            return result

        for i in range(3):
            new = await call("cad_document", action="create", path=f"text{i}.cdw")
            doc = new["document_id"]
            notes = [{"id": f"text{j}", "op": "drawing_text", "position": [30, 40 + 10*j],
                      "text": f"Проба {j}"} for j in range(12)]
            plan = await call("cad_plan", document_id=doc, summary=True,
                              payload={"view": "main", "frame": "view_mm", "operations": notes})
            start = time.perf_counter()
            batch = await call("cad_apply", document_id=doc, plan_id=plan["plan_id"], batch=True,
                               expected_revision=plan["revision"], idempotency_key=f"notes-{i}")
            print(f"cad_apply (MCP) {time.perf_counter() - start:.3f} s")
            require(batch.get("counts") == {"verified": len(notes)}, batch)
            check = await reopen(doc, batch["revision"], f"saved{i}.cdw")
            require(all(check["objects"][note["id"]]["status"] == "verified" for note in notes), check)
            require(check["annotation_summary"]["drawing_texts"] == len(notes), check["annotation_summary"])

        new = await call("cad_document", action="create", path="mix.cdw")
        doc = new["document_id"]
        ops = []
        for kind in ("drawing_text", "leader", "datum_base", "rectangle", "tolerance"):
            card = await call("cad_commands", action="describe", tool_id=kind)
            op = card["execution"][0]["example"]
            if kind == "rectangle":
                op["corners"] = [{"kind": "plain"}, {"kind": "chamfer", "l1": 2, "l2": 1},
                                 {"kind": "fillet", "radius": 2}, {"kind": "plain"}]
            ops.append(op)
        plan = await call("cad_plan", document_id=doc, summary=True,
                          payload={"view": "main", "frame": "view_mm", "operations": ops})
        batch = await call("cad_apply", document_id=doc, plan_id=plan["plan_id"], batch=True,
                           expected_revision=plan["revision"], idempotency_key="mixed")
        require(batch.get("counts") == {"verified": 5}, batch)
        line = await call("cad_command", action="create", tool_id="line", document_id=doc, view="main",
                          expected_revision=batch["revision"], idempotency_key="line",
                          parameters={"Начальная точка": [10, 20], "Длина": 15, "Угол наклона": 90, "Стиль": "Тонкая"})
        require(line["status"] == "verified", line)
        edit = await call("cad_command", action="edit", tool_id="line", document_id=doc, view="main",
                          object_ref=line["object_ref"], expected_revision=line["revision"],
                          idempotency_key="style", parameters={"Стиль": "Осевая"})
        require(edit["status"] == "verified", edit)
        mixed = await reopen(doc, edit["revision"], "mixed.cdw")
        statuses = {k: obj["status"] for k, obj in mixed["objects"].items()}
        require(len(statuses) == 6 and set(statuses.values()) == {"verified"}, statuses)
        print(json.dumps(statuses, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(run())
