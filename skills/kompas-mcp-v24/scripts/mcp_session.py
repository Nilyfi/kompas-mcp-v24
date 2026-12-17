"""Keep one local KOMPAS MCP stdio session open for successive JSON lines."""

import argparse
import asyncio
import base64
import json
import os
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


async def discover(session):
    tools = {}
    cursor = None
    while True:
        page = await session.list_tools(cursor=cursor)
        tools.update((tool.name, tool) for tool in page.tools)
        cursor = page.nextCursor
        if not cursor:
            return tools


def call_arguments(request):
    if request.keys() - {"tool", "arguments", "arguments_file", "save"}:
        raise ValueError("Unknown request field")
    if "arguments_file" in request:
        if "arguments" in request or not isinstance(request["arguments_file"], str):
            raise ValueError("Use either arguments or the path in arguments_file")
        arguments = json.loads(Path(request["arguments_file"]).read_text(encoding="utf-8-sig"))
    else:
        arguments = request.get("arguments", {})
    if not isinstance(arguments, dict) or not isinstance(request.get("save", False), bool):
        raise ValueError("arguments must be a JSON object and save must be a boolean")
    return arguments


def save_bytes(directory, suffix, data):
    with tempfile.NamedTemporaryFile(dir=directory, prefix="cad-", suffix=suffix, delete=False) as output:
        output.write(data)
        return output.name


def show_reply(reply, directory, save):
    images = []
    for block in reply.content:
        if block.type == "image":
            suffix = ".png" if block.mimeType == "image/png" else ".img"
            images.append(save_bytes(directory, suffix, base64.b64decode(block.data, validate=True)))
    result = reply.structuredContent
    if result is None:
        result = {"text": [block.text for block in reply.content if block.type == "text"]}
    response = {"isError": reply.isError, "result": result, "images": images}
    if save:
        data = json.dumps(response, ensure_ascii=False, indent=2).encode("utf-8")
        path = save_bytes(directory, ".json", data)
        emit({"isError": reply.isError, "saved": path, "images": images})
    else:
        emit(response)


async def run(server_args, directory):
    # Import the installed wheel even when the caller's current directory contains sources.
    install_folders = ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)")
    process = StdioServerParameters(
        command=sys.executable,
        args=["-P", "-X", "utf8", "-m", "kompas_mcp24", *server_args],
        env={name: os.environ[name] for name in install_folders if name in os.environ},
    )
    async with stdio_client(process) as (reader, writer), ClientSession(reader, writer) as session:
        hello = await session.initialize()
        tools = await discover(session)
        emit({"server": hello.serverInfo.name, "version": hello.serverInfo.version,
              "tools": list(tools), "outputs": str(directory)})
        while line := await asyncio.to_thread(sys.stdin.readline):
            if not line.strip():
                continue
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError("Expected one JSON object per line")
                if request == {"quit": True}:
                    return
                if request == {"tools": True}:
                    tools = await discover(session)
                    emit({"tools": list(tools)})
                    continue
                if set(request) == {"schema"}:
                    tool = tools[request["schema"]]
                    emit({"name": tool.name, "description": tool.description, "inputSchema": tool.inputSchema})
                    continue
                name = request.get("tool")
                if not isinstance(name, str) or name not in tools:
                    raise ValueError("Choose a tool advertised by this server")
                arguments = call_arguments(request)
            except (ValueError, KeyError, TypeError, OSError) as exc:
                emit({"client_error": str(exc)})
                continue
            # Transport or output failures terminate this session. Never replay a write here.
            reply = await session.call_tool(name, arguments)
            show_reply(reply, directory, request.get("save", False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--outputs", type=Path, help="Directory for images and requested JSON reports")
    parser.add_argument("server_args", nargs=argparse.REMAINDER, help="After --, arguments for kompas_mcp24")
    options = parser.parse_args()
    args = options.server_args
    if args[:1] == ["--"]:
        args = args[1:]
    directory = options.outputs.resolve() if options.outputs else Path(tempfile.mkdtemp(prefix="cad24-mcp-"))
    directory.mkdir(parents=True, exist_ok=True)
    sys.stdin.reconfigure(encoding="utf-8-sig")
    sys.stdout.reconfigure(encoding="utf-8")
    asyncio.run(run(args, directory))


if __name__ == "__main__":
    main()
