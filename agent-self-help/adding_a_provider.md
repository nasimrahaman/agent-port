# Adding a provider or backend

[Guide index](llms.md) · [Feature matrix](feature_matrix.md) · [Provider implementations](providers.md)

Start here to add a coding CLI or a missing execution mode. For another API URL behind an existing CLI, use an [endpoint profile](permissions_and_endpoints.md) instead. A provider owns a conversation format and CLI. A backend describes how AGP drives that CLI. Discovery and live interaction need separate evidence of ownership.

## 1. Define the contract before registering it

Capture a small, sanitized example of the first prompt, follow-up, resume in a new process, failure and cancellation. Identify the durable conversation ID and the signal that a turn finished. Write an executable fixture like [`tests/agy_fixture.py`](../tests/agy_fixture.py) or [`tests/provider_fixture.py`](../tests/provider_fixture.py). Record arguments and synthetic IDs so a test can detect duplicate prompts.

Use [`Antigravity`](../src/agport/adapters.py) and [`agy.py`](../src/agport/agy.py) as a worked example of a separate implementation. For a CLI with a bidirectional RPC protocol, follow [`Codex.start` and `Codex.run`](../src/agport/providers.py).

- Add an `Adapter` entry to `ADAPTERS` with the binary, supported backends, default, login status arguments, effort levels and credential variables. Check the inherited defaults for `compact`, `permission_modes`, `launch_effort` and `backends`. A smaller supported set is useful when only one interface can be driven reliably.
- Review [`common.py`](../src/agport/common.py) alongside the adapter. `PROVIDERS` includes the offline `echo` provider. Native choices and coding providers draw from `ADAPTERS`. `session_options`, `can_steer`, `budget_enforcement` and `capabilities` contain assumptions shared by today's providers. Registration alone can advertise unsupported context, resume, budgets, PTY steering or output schemas.
- Update [`validate_options`](../src/agport/options.py) and [`Port.create`](../src/agport/daemon.py) as needed. Ensure invalid combinations fail before session or worktree creation. Check the choices in [CLI](../src/agport/cli.py), [Python](../src/agport/client.py) and [MCP](../src/agport/mcp.py), including the smaller catalog exposed to a child.
- If adding an entirely new backend name, audit every `exec`, `protocol` and `pty` comparison. For example, persistence currently follows `backend != "exec"`. A fourth mode would inherit that assumption.

Inspect the capabilities of the checked-out Python code without starting a daemon.

```sh
python - <<'PY'
from agport.common import capabilities
for provider, info in capabilities().items():
    for backend, spec in info["backends"].items():
        print(provider, backend, spec["steer"], spec["budget_enforcement"], spec["session_options"])
PY
```

## 2. Connect launch and turn handling

| Responsibility | Code to follow | Check |
| --- | --- | --- |
| Build the process | [`providers.launch` and `Launch`](../src/agport/providers.py), `Adapter.command` | Preserve the filtered environment, cwd, AGP parent ID, per-worker temporary files and the selected MCP servers. Decide whether the prompt travels by argument, stdin or protocol exactly once. |
| Consume one turn | `Worker.start`, `Worker.run` and `Adapter.turn` | Emit the native ID as soon as known. Handle malformed frames, provider errors, early EOF and missing answers. Return one answer for the requested turn. |
| Reuse or restart | `Worker.reusable`, `Worker.close` and [`Port.run_turn`](../src/agport/daemon.py) | Resume from the saved ID after eviction or a daemon restart. Check effort overrides and changes to resolved endpoint settings. Keep protocol reads under one owner during cancellation. |
| Normalize events | [`ProviderEvents`](../src/agport/event_mapping.py), [`TurnJournal`](../src/agport/journal.py), [`Accounting`](../src/agport/accounting.py) | Preserve call IDs and parent IDs. Identify cumulative counters versus deltas. Verify [budgets](events_and_budgets.md) with detailed logging disabled. |
| Permissions and identity | [`permissions.py`](../src/agport/permissions.py), [`endpoints.py`](../src/agport/endpoints.py), [`readiness.py`](../src/agport/readiness.py) | Register provider-specific settings and secret variables. Capture requested and observed modes separately. Parse local version and authentication evidence with synthetic credentials. |

### Extra contracts for interactive modes

A protocol worker can accept multiple turns and still lack steering. Verify an acknowledgement path in [`steering.py`](../src/agport/steering.py) before enabling it. An uncertain delivery must never trigger automatic replay.

A PTY needs a reliable completion mechanism. See [`Terminal.start` and `report`](../src/agport/terminal.py), [`agy_pty.py`](../src/agport/agy_pty.py) and [`pty_steering.py`](../src/agport/pty_steering.py). Test cold start, follow-ups, interactive attach and detach, cancellation, stale notifications and cleanup. A quiet screen gives no proof of completion.

## 3. Check integrations outside the adapter

Search for explicit provider branches. Generic code sometimes falls through to one existing provider's format.

```sh
git grep -nE 'ADAPTERS|provider_home|== "(agy|claude|codex)"' -- src/agport
```

- **Discovery** — [`native.provider_home` and `scan`](../src/agport/native.py) enumerate providers, including when the caller supplied no filter. Either implement safe discovery or explicitly skip an unsupported provider. A missing home mapping can break unrelated `ls` calls. Antigravity's [SQLite reader](../src/agport/agy_native.py) shows how a different storage format fits in.
- **External control** — [`Port.external`](../src/agport/daemon.py) has provider-specific branches. Guard against falling through to Codex live control. Verify external waits, transcript timestamps, locking, native ID matching, saved-session adoption and duplicate ownership. See [Native sessions](native_sessions.md).
- **Read surfaces** — [`context.py`](../src/agport/context.py), [`search.py`](../src/agport/search.py) and [`overview.py`](../src/agport/overview.py) each interpret native data. Test partial transcripts and unavailable context without manufacturing completion or token counts.
- **Skills and tools** — [`skill.manage`](../src/agport/skill.py) maps user-level install directories. [`session_skills.py`](../src/agport/session_skills.py) handles per-session assignments. Verify native staging, MCP fallback, filtered aliases and delegation limits separately. See [MCP and skills](mcp_and_skills.md).

## 4. Prove the change

Exercise the actual CLI, SDK and MCP paths against fixture binaries. Start with [`PortTestCase`](../tests/test_port.py) for the temporary homes and daemon. Extend its fixture setup so the new provider cannot accidentally run a real model. Check [`test_backends.py`](../tests/test_backends.py) for the lifecycle cases and [`test_agy.py`](../tests/test_agy.py) for an example provider test suite.

```sh
PYTHONPATH=tests python -m unittest -v test_backends test_agy test_readiness
```

Update the [matrix](feature_matrix.md), [README](../README.md) and [operating guide](../src/agport/skills/agent-port/SKILL.md) with what the tests establish. The [development guide](development.md) covers the full suite and packaging.
