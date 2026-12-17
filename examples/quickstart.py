"""Build, verify and reopen a synthetic section through the installed stdio server."""

import asyncio
import hashlib
import json
from pathlib import Path
import sys
import tempfile

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def run():
    root = Path(tempfile.mkdtemp(prefix="kompas-mcp-demo-"))
    print(f"Workspace: {root}", flush=True)
    plan_data = json.loads(Path(__file__).with_name("section.json").read_text(encoding="utf-8"))
    process = StdioServerParameters(
        command=sys.executable,
        args=["-P", "-X", "utf8", "-m", "kompas_mcp24", "--backend", "offline",
              "--workspace", str(root), "--state-dir", str(root / "journal")],
        cwd=str(root),
    )
    async with stdio_client(process) as (reader, writer), ClientSession(reader, writer) as session:
        server = (await session.initialize()).serverInfo
        print(f"{server.name} {server.version} (offline)")

        async def call(name, **args):
            reply = await session.call_tool(name, args)
            if reply.isError:
                raise RuntimeError(f"{name}: {reply.structuredContent or reply.content}")
            return reply.structuredContent

        doc = await call("cad_document", action="create", path="demo.cad24.json",
                         metadata={"views": {"section": {"origin": [0, 0], "scale": 1, "angle_deg": 0}}})
        key = doc["document_id"]
        plan = await call("cad_plan", document_id=key, payload=plan_data)
        if plan["status"] != "ready":
            raise RuntimeError(plan.get("issues", plan["status"]))
        result = await call("cad_apply", document_id=key, plan_id=plan["plan_id"],
                            expected_revision=plan["revision"], idempotency_key="demo-1")
        if result["status"] != "verified":
            raise RuntimeError(result["status"])
        path = root / "checkpoint.cad24.json"
        saved = await call("cad_checkpoint", document_id=key, destination=str(path),
                           expected_revision=result["revision"])
        if hashlib.sha256(path.read_bytes()).hexdigest() != saved["sha256"]:
            raise RuntimeError("Checkpoint hash mismatch")
        reopened = await call("cad_document", action="open", path=str(path))
        observed = await call("cad_inspect", document_id=reopened["document_id"])
        statuses = {op["id"]: observed["objects"][op["id"]]["status"] for op in plan_data["operations"]}
        if not observed["scope_complete"] or set(statuses.values()) != {"verified"}:
            raise RuntimeError(statuses)
        print(json.dumps(statuses, sort_keys=True))


if __name__ == "__main__":
    asyncio.run(run())
