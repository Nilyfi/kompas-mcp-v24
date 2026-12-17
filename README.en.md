# KOMPAS MCP v24

[Русский](README.md) · [Releases](https://github.com/Nilyfi/kompas-mcp-v24/releases/latest) · [Tests](https://github.com/Nilyfi/kompas-mcp-v24/actions/workflows/tests.yml)

A local Model Context Protocol server for **2D drafting in KOMPAS-3D v24**. Inspect CDW documents, look up commands, create geometry, edit annotations and compare the requested properties with an independent API7 readback. The server uses stdio. Its command catalog, tool descriptions and diagnostics are primarily in Russian.

The server can read views, tolerances, leaders, dimension labels, drawing styles and nested macro geometry. It exposes 26 typed operations. Check the command card for the routes available in the active backend. Native 3D modeling is outside the scope of this release.

## Quick start

Use Python 3.12 or later. Native operations require Windows x64, 64-bit Python, KOMPAS-3D v24 with its COM API registered, and pywin32. KOMPAS and its help files are installed separately.

```powershell
git clone https://github.com/Nilyfi/kompas-mcp-v24.git
Set-Location kompas-mcp-v24
py -3.12 -m venv .venv
$python = (Resolve-Path '.venv/Scripts/python.exe').Path
& $python -m pip install ".[kompas]"
& $python -P examples/quickstart.py
```

The example launches the offline server in a temporary directory, builds a circle, axes and a hatch, saves a checkpoint and verifies all three objects after reopening. It uses no CAD application. On Linux, create a virtual environment with `python3.12 -m venv .venv`, then use `.venv/bin/python -m pip install .` and `.venv/bin/python -P examples/quickstart.py`.

To install a prebuilt package, download the wheel and checksums from [v0.1.8](https://github.com/Nilyfi/kompas-mcp-v24/releases/tag/v0.1.8), verify SHA-256, then run `python -m pip install "./kompas_mcp_v24-0.1.8-py3-none-any.whl[kompas]"` in your environment. The wheel includes a Russian-language [agent skill](skills/kompas-mcp-v24/SKILL.md).

## Connect a client

Replace both paths with absolute paths on your machine. Pick a dedicated workspace.

```json
{
  "mcpServers": {
    "kompas-v24": {
      "command": "C:/CAD/kompas-mcp-v24/.venv/Scripts/python.exe",
      "args": ["-P", "-X", "utf8", "-m", "kompas_mcp24", "--backend", "offline", "--workspace", "C:/CAD/work"]
    }
  }
}
```

List tools, then call `cad_commands` with `{"action":"list","section":"mcp","limit":50}`. Use `{"action":"describe","tool_id":"rectangle"}` to see the schema and execution routes. The optional local catalog uses installed Russian v24 help archives.

| Backend | Behavior |
|---|---|
| `offline` | Default simulator. Files use the `.cad24.json` extension. |
| `inspect` | Read saved metadata without COM or inspect a copy through an existing idle CAD instance. |
| `shared --private` | Start a new hidden instance for private copies. Refuse to attach when CAD is already running. Pass each flag as a separate argument. |
| `shared` | Work on a background copy. Add `--panel` for explicitly authorized edits in an attached, visible document. |
| `kompas --trial` | Experimental mode with a dedicated visible instance and separate copies. |

## Verify every write

1. Open a copy with `cad_document`. Keep the returned document ID and revision.
2. Use `cad_inspect` to check views, object references, warnings and coverage. A complete inventory can still contain unreadable geometry.
3. Build a plan with `cad_plan`. Pass the plan ID, expected revision and a unique idempotency key to `cad_apply`. Use `cad_edit` for a supported patch to an existing object.
4. Inspect the result. If the outcome is uncertain, reconcile it before attempting another write.
5. Save a separate checkpoint with `cad_checkpoint`, reopen it and verify critical properties. Object references are local to an opening.

API edit consent and UI control are separate. A UI step requires an explicit handoff and an operator or compatible client to perform the input. The client can receive file paths, geometry, annotations and images. Read [Security](SECURITY.md) before connecting sensitive data.

[Tool guide (Russian)](docs/guide.md) · [Contributing](CONTRIBUTING.md) · [Third-party notices](THIRD_PARTY_NOTICES.txt)

## License

KOMPAS MCP v24 is available under the [MIT License](LICENSE). © 2026 Nilyfi.

This is an independent project. Parts of the Windows adapter are adapted from [noki1928/kompas-mcp](https://github.com/noki1928/kompas-mcp) under MIT.
