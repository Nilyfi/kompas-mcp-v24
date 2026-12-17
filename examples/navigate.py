"""Ask the local MCP navigator from an existing agent session. Uses only offline mode."""

import argparse
import asyncio
import json
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def query(task, limit):
    project = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(prefix="kompas-navigator-") as tmp:
        args = ["-m", "kompas_mcp24", "--backend", "offline", "--state-dir", str(Path(tmp)/"state"),
                "--workspace", str(Path(tmp)/"drawings")]
        process = StdioServerParameters(command=sys.executable, args=args, cwd=str(project),
                                        env={"PYTHONIOENCODING": "utf-8"})
        async with stdio_client(process) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            answer = await client.call_tool("cad_navigate", {"task": task, "limit": limit})
            if answer.isError:
                raise SystemExit(str(answer.structuredContent or answer.content))
            return answer.structuredContent


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task")
    parser.add_argument("--limit", type=int, default=3)
    opts = parser.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(asyncio.run(query(opts.task, opts.limit)), ensure_ascii=False, indent=2))
