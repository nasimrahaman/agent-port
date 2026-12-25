# Session status, search and dashboard

[Guide index](llms.md) · [Native sessions](native_sessions.md) · [Events and budgets](events_and_budgets.md)

Use `overview` to triage, `search` to locate a conversation by content, and `show`, `logs` or `inspect` for evidence. The read-only dashboard is a separate consumer of session and event APIs. If one surface omits a session, check its scope and filters first.

## Missing or duplicated sessions

| Surface | Default selection |
| --- | --- |
| `agp ls` | Open managed and external sessions. `--managed` narrows it. `--all` additionally includes closed managed rows. |
| `agp discover` | Open external conversations. `--all` scans saved history as well. |
| `agp overview` | Open managed and external sessions, prioritized and bounded. |
| `agp search QUERY` | Managed history and provider transcripts, including saved history. `--open` limits the result. |
| [`Client.list`](../src/agport/client.py) and dashboard | Managed by default. Opt into open external sessions with `native=True` or `--native`. |
| [MCP `list`](../src/agport/mcp.py) | Managed sessions. Run the operator server with `--native` for the separate `discover` tool. |

[`Port.dispatch`](../src/agport/daemon.py) restricts scoped requests to descendants and forces managed-only reads. An open managed owner suppresses the matching external row. For missing external sessions, check [registration and transcript sources](native_sessions.md) in the daemon's environment.

## Why is this session marked blocked?

1. [`overview.report`](../src/agport/overview.py) accepts a running managed agent's report about itself. A summary is 1–500 characters and the state is `working`, `blocked`, `needs-input` or `done`. A report writes a turn event.
2. `managed_summary` combines the stored `status` with [`Store.brief`](../src/agport/store.py) for the current turn. Check `basis` to see how `state` was derived. A `done` report stays provisional until completion. A blocked or needs-input report can survive successful completion. Terminal errors take precedence.
3. `native_summary` and `read_tail` combine registration, provider state and bounded transcript reads. Codex lifecycle events can refine an open thread's state. Missing history limits the evidence. Keep `open` distinct from `running`.
4. `page` orders attention flags first, then running work, then other sessions. Check denials and permission fallback as well as state. Counts cover filtered rows before pagination. Use `next_offset` even when a page holds fewer than `limit` entries. The default 8192-byte JSON bound can reduce the first oversized row to identifiers and state with `truncated=true`.

## Search and jump to a hit

[`search.search`](../src/agport/search.py) scans on demand in a worker thread with a read-only SQLite connection. It matches literal, case-insensitive text in managed prompts, corrections and messages, and in native conversation text. Tool payloads are excluded. `journal_hit` and `transcript_hits` share a deduplication key based on native identity when available. The latest hit wins, with a managed event preferred on an exact tie.

`id` identifies the owning session when available. `source`, `ref` and `after` identify where to read the matching history. A pre-adoption hit can have a managed ID and a native reference. Use `logs` for managed hits and `inspect` for native hits. Preserve the cursor units for each source.

## Dashboard

[`dashboard.py`](../src/agport/dashboard.py) serves [dashboard.html](../src/agport/dashboard.html) on loopback or embeds a snapshot. `--native` adds open external sessions. `activity` rechecks external visibility and returns up to 100 events. Preserve the read-only routes, escaped embedded data, private exclusive snapshot creation and secret URL path.

For SSH forwarding, the browser's local port can differ from the remote port. A 403 means the request failed the single loopback `Host` check. A 404 can mean the random URL path was lost. Keep the entire printed path, including the trailing slash. Avoid logging tokens or snapshots.

**Test entry points.** [test_overview.py](../tests/test_overview.py) covers report precedence, scoped access and multibyte page limits. [test_port.py](../tests/test_port.py) covers search, forwarded hosts and escaping. See [test_native.py](../tests/test_native.py) and [test_agy.py](../tests/test_agy.py) for native evidence and deduplication.
