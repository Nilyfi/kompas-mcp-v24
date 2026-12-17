# Security and data handling

Use the server only with a trusted MCP client and a dedicated local workspace. The MCP connection uses stdio. The server does not require a web listener. The client decides what to send to a model or another service.

- Tool responses can contain document paths, geometry, annotations, title blocks, images and diagnostic details. Check your client's retention and sharing policy before using confidential files.
- Keep the workspace, journal, help cache, recovery copies and checkpoint manifests private. Use separate directories for unrelated projects. Keep backups outside the working directory.
- Start in `offline`. Use `--backend shared --private` for newly launched hidden sessions. Normal `shared` can use a running KOMPAS instance. The control panel requires separate authorization for API edits to an attached document and for a UI handoff.
- Access to the local account and its control panel is privileged. These safeguards cannot isolate a hostile process running as the same user. Do not expose the server directly to untrusted clients.
- Treat documents, archives, links and embedded text as input data. Use trusted installations and help archives. Never execute commands copied from a document automatically.
- If an edit is interrupted, inspect the document before retrying. Do not reuse stale object references after reopening a document.

## Reporting an issue

Please use [private vulnerability reporting](https://github.com/Nilyfi/kompas-mcp-v24/security/advisories/new) for security issues. Include the server version, operating system, backend and a minimal synthetic example. Omit tokens, private paths, CAD files, complete journals and screenshots with sensitive content. For ordinary bugs, use [GitHub Issues](https://github.com/Nilyfi/kompas-mcp-v24/issues).
