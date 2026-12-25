# Native conversations

[Guide index](llms.md) · [Managed sessions](managed_sessions.md) · [Observability](observability.md)

A reference like `codex:<uuid>` names a provider conversation. It can point to an AGP-owned conversation, an open external process or a saved transcript. Determine that state before dispatching. External discovery and control require operator scope.

## Locate the session

[`native.scan`](../src/agport/native.py) combines ownership signals and transcripts. `native.resolve` accepts unique prefixes of at least six characters. Prefer full provider-prefixed IDs in automation.

| Provider | Root in the daemon's environment | Evidence |
| --- | --- | --- |
| Codex | `CODEX_HOME` or `~/.codex` | `codex_live` tests locks in `thread-writer-locks/`. Saved sessions use JSONL rollouts. Lock file existence alone proves nothing. |
| Claude | `CLAUDE_CONFIG_DIR` or `~/.claude` | `claude_live` checks process registrations under `sessions/`. History lives under `projects/`. Look for an inbox or tmux pane on the peer registration. |
| Antigravity | `~/.gemini/antigravity-cli` | [`agy_native.scan`](../src/agport/agy_native.py) checks presence locks, `conversation_summaries.db` and per-conversation databases. `events` projects steps into visible messages. |

For a missing row, compare `agp discover --all` with `agp ls --managed`. [`Port.owners`](../src/agport/daemon.py) maps native IDs of open managed sessions to AGP IDs. Discovery suppresses those duplicates. Check the original workspace, daemon home variables and whether the client is scoped before changing a scanner. Use [`native.inspect`](../src/agport/native.py) for read-only history.

## Follow a send

[`Client.send`](../src/agport/client.py) uses `send_ref` for a provider-prefixed target. [`Port.external`](../src/agport/daemon.py) resolves ownership under the registry lock. It must choose one path, since a live request can succeed even if AGP loses the acknowledgment.

| State | Path |
| --- | --- |
| Open managed owner | Forward to `Port.send` on the existing row. Use its AGP name or ID for managed steering, queueing, effort and turn guards. |
| Saved, adoptable | Check prompt and capacity, then `Port.adopt` records a managed row in the original workspace and resumes the native ID on send. |
| Open external Codex | [`control.command`](../src/agport/control.py) connects to the provider's local app-server control socket. A loaded idle thread can start a turn. An active thread needs a matching turn ID for steering or interruption. |
| Open external Claude | [`claude_live.send`](../src/agport/claude_live.py) checks the registered local peer and posts to its inbox. Explicit `--tmux` checks an idle pane, foreground process and input line. A post gives no completed-turn guarantee. |
| Open external Antigravity | Inspect or watch. Exit the original CLI before resuming under AGP. |
| Unverified ownership | Reject the write. Inspect the provider process and its registration or locks. |

Explicit `adopt` lets the caller choose a name, backend, permission mode, [skills and MCP settings](mcp_and_skills.md). An existing owner must match explicitly requested settings. Adoption requires a saved transcript and available workspace. On a later cold start, `Port.send` rechecks ownership and workspace for an adopted session.

## Waiting without adoption

- [`native_wait.capture`](../src/agport/native_wait.py) arms a watch **before** a live send. A reply can reach disk before the transport returns. `Watch` follows JSONL byte offsets or Antigravity steps and checks file identity.
- `wait --next` anchors at the current end. `--after` resumes from a transcript cursor. `--turn-id` selects a Codex provider turn. Managed `--turn` numbers and [journal sequences](events_and_budgets.md) belong to separate namespaces.
- `Client._native_wait` carries state between long polls. The result includes `evidence` and `attribution`. Claude post matching is inferred with `confirmed=false`. On `NativeWaitTimeout` inspect `.record` and the transcript before deciding whether another send is warranted.

**Test entry points.** [test_native.py](../tests/test_native.py) covers ownership, adoption and live Codex control. [test_claude_live.py](../tests/test_claude_live.py) exercises peer and pane guards. [test_native_wait.py](../tests/test_native_wait.py) covers cursor races and attribution. [test_agy.py](../tests/test_agy.py) has provider-specific database fixtures.
