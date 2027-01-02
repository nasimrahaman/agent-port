# MCP and skills

[Guide index](llms.md) · [Provider processes](providers.md) · [Permissions and endpoints](permissions_and_endpoints.md)

AGP both **serves tools** for managing sessions and **assigns other servers** to coding CLIs. Locate the missing tool in the right catalog first. A skill is a separate bundle of instructions, optionally exposed via AGP's `read_skill` tool.

## Change AGP's tool surface

1. [`mcp.py`](../src/agport/mcp.py) implements the stdio server. `TOOLS` and `NATIVE_TOOLS` define schemas, `catalog` specializes them for the caller, `invoke` dispatches to [`Client`](../src/agport/client.py), and `handle` wraps JSON-RPC replies. Keep stdout clean for the protocol.
2. `agp mcp` serves the operator. `--native` adds access to [external conversations](native_sessions.md). [`providers.agp_tools`](../src/agport/providers.py) supplies a separate `python -m agport.mcp` command with `--home`, `--parent` and assigned names for managed coding workers. The scoped catalog includes `report`, excludes operator-only tools and limits what `new` advertises. `new --no-agp-tools` and foreground `run` skip injection. These workers may still use native skills and explicitly selected MCP servers.
3. [`Port.dispatch`](../src/agport/daemon.py) and [`validate_options`](../src/agport/options.py) enforce scope even if a caller bypasses the catalog. `max_children=0` prevents creation. The AGP server remains available, including progress reporting. Test direct invocation as well as schema visibility.

## Trace a named MCP server

`--mcp db` selects the operator's `[mcp.db]` in `AGP_HOME/config.toml`. The name is local. [`mcp_registry.edit`](../src/agport/mcp_registry.py) serializes registry edits and atomically replaces the config. See the [README examples](../README.md) for registering a stdio command or HTTP URL.

| Question | Follow |
| --- | --- |
| Who receives it? | `mcp_registry.select` checks names against the registry and parent's grants. Children must request aliases explicitly. |
| Which tools are accessible? | `--allow-tool` and `--deny-tool` constrain a registry alias. `--allow-mcp-tool db.query` and `--deny-mcp-tool db.write` narrow it on `new` or `adopt`. `session_tools` carries restrictions into descendants. `restrict` reapplies current registry policy each turn. |
| Who may approve a call? | `--approve-tool query` or `--approve-tools` requests provider auto-approval. Approval cannot grant a filtered tool. Inspect `configure_mcp` and the provider's command builder. |
| Where do secrets come from? | [`Endpoints.for_session`](../src/agport/endpoints.py) and `mcp_registry.resolve` resolve daemon environment references for the worker. `--header-env X-Key=VAR` names a variable. Custom `Authorization` conflicts with `--bearer-token-env`. Keep resolved values out of session rows, errors and logs. |
| What about other servers? | Without `--strict-mcp` the CLI can also load its configured servers. Claude accepts the flag on all three backends. AGP passes `--strict-mcp-config` to exclude user, project and plugin servers while keeping AGP's server. Built-ins and managed policy still apply. Codex and Antigravity reject strict mode before launch, including delegation from a strict parent. |

[`providers.configure_mcp`](../src/agport/providers.py) leaves unfiltered connections to the provider. For filtered aliases it writes private settings and launches [`_mcp_filter.py`](../src/agport/_mcp_filter.py) as a stdio relay. The relay connects upstream over stdio or Streamable HTTP. Filter each `tools/list` page and independently authorize each `tools/call`, including direct calls from a stale catalog. Preserve cursors, server-initiated requests and error IDs. Filtered HTTP servers need explicit credentials. Alias restrictions cover that connection's tools only. Other connections, prompts, resources and shell access remain separate.

Two provider-specific paths are easy to miss when debugging credentials.

- For unfiltered Codex servers, [`codex_command`](../src/agport/providers.py) writes private worker files. HTTP headers use `http_headers_helper`. A stdio server with its own environment goes through [`_mcp_exec.py`](../src/agport/_mcp_exec.py) so values stay out of the CLI arguments and sibling servers.
- Antigravity also accepts a private `--mcp-config` file. [`agy.servers`](../src/agport/agy.py) rejects the reserved `agp` name and collisions with named aliases. `agy.command` merges the file with assigned aliases and the delegation server in the worker's workspace.

## Trace an assigned skill

- [`session_skills.paths`, `select` and `settings`](../src/agport/session_skills.py) accept an operator's directory or `SKILL.md` path. Explicit YAML must contain a name and description. Plain Markdown uses the directory name and first paragraph within a 16 KiB prefix. Reject conflicting case-folded names and cap the catalog at 32 KiB. Children can select granted names and inherit the parent's mode.
- **Native** is the default for new assignments. Claude gets a private plugin and Antigravity gets a private workspace with `.agents/skills`. Codex mixes original roots for authored headers with staged roots for plain Markdown via `Launch.codex_skill_roots`. Both app-server transports use those roots. Only worker copies get generated headers. Keep original paths in session records and count generated bytes toward the 64 MiB staging limit. Preserve the 4096-entry limit and file checks.
- **MCP** is explicit and also the fallback for legacy rows missing a mode. `Port.run_turn` prepends the catalog to the provider's instructions. `read_skill` reads assigned UTF-8 files lazily with a 256 KiB limit. Preserve directory-relative file checks. Keep persisted user instructions and prompts unchanged.
- The [bundled AGP skill](../src/agport/skills/agent-port/SKILL.md) teaches agents to use this tool. [`prime.py`](../src/agport/prime.py) reads its guide offline. [`skill.py`](../src/agport/skill.py) handles installation. These are separate from a managed session's assignments.

**Regression checks.** [test_mcp_registry.py](../tests/test_mcp_registry.py) covers registration, secret handling and provider launch. [test_mcp_controls.py](../tests/test_mcp_controls.py) covers filtering, inheritance, approvals and strict mode. Use [test_session_skills.py](../tests/test_session_skills.py) for delivery and bundle safety, [test_skill.py](../tests/test_skill.py) for installation and [test_port.py](../tests/test_port.py) for MCP stdio and prime.
