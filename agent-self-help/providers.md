# Provider processes and backends

[Guide index](llms.md) · [Feature matrix](feature_matrix.md) · [Adding a provider](adding_a_provider.md)

If the wrong command ran, start in [`providers.launch`](../src/agport/providers.py). If an answer went missing, trace `Worker.run` into [`ADAPTERS`](../src/agport/adapters.py) or [`Terminal.turn`](../src/agport/terminal.py). For the selected identity, policy, environment or authentication see [permissions and endpoints](permissions_and_endpoints.md).

## Worker lifetime

1. [`Port.run_turn`](../src/agport/daemon.py) resolves endpoint settings, checks `Worker.reusable` and evicts an idle worker if necessary. Active tasks and resident processes count different things. Workers and private server sockets live in memory. A later process can resume the same native conversation.
2. `Worker.start` prepares schema files, [skills and MCP](mcp_and_skills.md), provider arguments, environment and stderr collection. `exec` handles one turn per launch. `protocol` and `pty` can retain a live process. Echo returns from `Port.run_turn` before constructing a worker.
3. The backend emits events to a fresh [turn journal](events_and_budgets.md) and returns answer text. `Port.record` checks native identity. `Port.run_turn` checks usage, answer length, redaction and schema. Clear any per-turn callbacks before reusing a protocol stream.
4. A changed endpoint or launch-time effort can force a restart. Unconfirmed steering, failed runs, a Claude USD cap or a dead process prevent retention. `Worker.close` cleans up temporary files, stderr tasks and both process groups when a private server is present. Exercise cancellation during startup and cleanup.

## Provider stdout

[`receive`](../src/agport/providers.py) reads one JSON object per line for all three providers on stdio. It discards up to 256 lines and 256 KiB of diagnostics before each object. Never log the skipped bytes or parse JSON embedded in a warning. A line starting with `{` after a UTF-8 BOM or whitespace must parse. Malformed objects and JSON values of other types fail the turn. In `claude_events` only a timeout or `ProviderEOF` can release a held success while waiting for a steering acknowledgment. Exercise both cases with [test_foreground.py](../tests/test_foreground.py) and [test_steering.py](../tests/test_steering.py).

## Follow one provider

| Provider | Find the launch | Find the answer |
| --- | --- | --- |
| Codex | [`codex_command`, `codex_stdio`, `start_codex_server`](../src/agport/providers.py) | `codex_exec` reads JSON lines, `Codex.run` and `follow` handle app-server messages |
| Claude | [`claude_command`](../src/agport/providers.py) | `claude` and `claude_events` handle print mode with streamed JSON output and protocol's streamed input |
| Antigravity | [`agy.command`](../src/agport/agy.py) | `agy.turn`, `measurement` and `delta` read output and usage. [`Antigravity.observe_stderr`](../src/agport/adapters.py) tracks denials |

**Codex.** Protocol initializes app-server over stdio, starts or resumes a thread and sends `turn/start`. Notifications can arrive before the acknowledgment. Preserve the early-event buffer and check the target IDs on steering and completion. Compaction uses `thread/compact/start`. Exec can also select a one-shot stdio server for compaction or certain combinations of native skills, schema and implicit effort. Check `codex_stdio` before assuming the process ran `codex exec`. On resume, an implicit effort default may require a fresh process after an override.

For foreground `--continue`, exec uses `codex exec resume --last`. With native skills it uses a one-shot stdio server because remote exec requires a thread UUID. On app-server, `Codex.latest_thread` requests the most recently updated top-level thread in the exact working directory. Keep `exec` in the source filter so switching backends preserves history. Only an empty lookup starts a fresh thread. Lookup failures and mismatched resume IDs stop before `turn/start`. See [test_foreground.py](../tests/test_foreground.py).

Foreground Codex exec also uses the one-shot server when `--max-tokens` accompanies `--continue` or `--resume`. The app-server reports per-call usage. Foreground runs have no saved baseline to subtract from cumulative exec counters.

**Claude.** A protocol turn can receive a result before a correction has been processed. Follow [`Steering.claude_event` and `claude_input`](../src/agport/steering.py) alongside `claude_events`. A provider continuation can still belong to one AGP turn. Claude and Antigravity take effort at launch, so check both entering and leaving an override.

**Antigravity.** Exec takes the prompt as an argument. Protocol uses a persistent JSON stream. On resume, restore the previous usage totals before processing a cumulative reading. For truncated or oversized prompts, inspect [`check_prompt`](../src/agport/daemon.py). Both Antigravity exec and PTYs enforce a byte limit below 128 KiB in addition to general prompt checks.

## PTYs

- [`terminal.py`](../src/agport/terminal.py) manages the pseudo-terminal, bounded display data, operator attachment and completion reports. The completion signal comes from Codex notify or provider hooks. See [`agy_pty.Interactive` and `hook`](../src/agport/agy_pty.py) for Antigravity startup and result handling.
- [`pty_steering.py`](../src/agport/pty_steering.py) resolves the active root turn on the worker's private Codex app-server or collects hook receipts for other providers. Keep automated corrections out of interactive keystrokes. A dialog could consume them as approvals.
- `agp attach ID -i` is operator-only and tied to a running PTY turn. Use Ctrl-] to detach. Plain `attach` follows journal events. A native CLI started outside AGP follows [different live-control paths](native_sessions.md).
- The [README](../README.md) records an Antigravity 1.6.4 timing issue. The first interactive prompt can run before MCP tools finish loading. Compare with a follow-up turn or a protocol launch when diagnosing missing tools.

## Reproduce

Extend [provider_fixture.py](../tests/provider_fixture.py) or [agy_fixture.py](../tests/agy_fixture.py) for wire changes. Use [test_backends.py](../tests/test_backends.py) for process reuse and resume, [test_agy.py](../tests/test_agy.py) for Antigravity startup, [test_port.py](../tests/test_port.py) for early Codex events and [test_steering.py](../tests/test_steering.py) for receipts, dialogs and cancellation. New provider work has its own [checklist](adding_a_provider.md).
