# Architecture and request flow

[Guide index](llms.md) · [Managed sessions](managed_sessions.md) · [Development](development.md)

AGP runs one Python daemon per private `AGP_HOME`. Clients submit local requests, an asyncio loop owns the session registry and SQLite writer, and external coding CLIs do the model work. Start here to trace a missing reply.

## Foreground execution

`agp run`, `agport.run` and `await agport.arun(...)` share [`foreground.py`](../src/agport/foreground.py). The caller owns the process and serializes access to a saved native ID. This path has no client RPC, daemon, Store or registry lock. Scoped callers cannot start an independent foreground turn. See [commands](../src/agport/skills/agent-port/references/commands.md#foreground-turns) and [results](../src/agport/skills/agent-port/references/output-schemas.md#foreground-results).

1. `_prepare` resolves paths, validates options and creates an invocation-local `Endpoints` from a snapshot of the environment. Keep secrets out of session options. Concurrent runs must never mutate `os.environ`.
2. `_execute` runs a [`Worker`](../src/agport/providers.py) with the same provider adapters as managed turns. `no_agp_tools` omits the AGP server, preapprovals and delegation hint. Explicit MCP servers and native skills still work.
3. `RunStream` uses `ProviderEvents` and `Accounting` with a synchronous callback. Redact before delivery. No raw provider dumps or managed journal detail caps apply. On a resumed turn the previous cumulative usage is unknown. A native Claude USD budget still applies to its process.
4. Close the worker before returning the result. CLI signals cancel the task. SDK cancellation re-raises `CancelledError` after cleanup. The CLI and sync SDK own a short-lived event loop with a timer for restricted hosts where thread wakeups fail. Keep the async caller's loop and signal handlers untouched.

Test with `python -m unittest discover -s tests -p test_foreground.py -v`. Fixtures check overlapping credentials, native resume, history controls, stream delivery, schema retries and process cleanup.

## Trace one request

```text
cli.execute / Python Session / mcp.invoke
    → Client.call → upgrade.request → transport.exchange
    → requests FIFO → Port.handle → Port.dispatch
        ├─ send → Port.send → Store.start → schedule Port.drive → acknowledge
        │                                    ↓
        │                    Worker.run → provider CLI → TurnJournal → Store
        └─ wait / events → Port.poll → read Store → return result or page

Port.handle → result file + done FIFO → transport.exchange → caller
```

1. [`cli.py`](../src/agport/cli.py) parses inputs and decides how to present the reply. [`client.py`](../src/agport/client.py) resolves caller-relative paths, selects operations and attaches `scope`. [`mcp.py`](../src/agport/mcp.py) builds a caller-specific schema and invokes the client. A few commands such as `prime` and registry edits run entirely in the caller.
2. [`upgrade.py`](../src/agport/upgrade.py) serializes submission and negotiates daemon versions. [`transport.py`](../src/agport/transport.py) uses a private `rpc-<ticket>` directory containing `in` and `out` JSON payloads and a completion FIFO named `done`. Only a short ticket enters the shared `requests` FIFO. Preserve atomic writes and release the submission lock before waiting on a reply.
3. [`daemon.py`](../src/agport/daemon.py) holds a process lock for one port. `transport.listen` schedules `Port.handle` per valid ticket. `Port.dispatch` routes by `op`, checks scope and returns data or a `PortError`. `Port.handle` serializes the result or error and tolerates a caller disappearing.
4. `Port.send` records the start and schedules `drive`. Its caller receives the session record before the provider outcome. A detached client leaves the task running. A separate `wait` reads the pinned turn. `events` pages by journal sequence. Both can long-poll through `Port.poll` and wake via `Port.notify`.
5. The client owns the temporary directory and removes it after the exchange. If a reply is lost after submission, inspect session state before dispatching more work. Repeating a mutating operation can duplicate a prompt or create a second session.

## SSH requests

[`ssh.py`](../src/agport/ssh.py) starts system SSH with `BatchMode=yes`. Both entry points use the destination account's ordinary local client, FIFO and daemon. There is no AGP network listener. A local `AGP_PARENT` cannot grant access to another machine.

| Caller | What crosses SSH | Where to debug |
| --- | --- | --- |
| `agp -H HOST …` | One shell-quoted remote CLI command with inherited stdio. Only `attach -i` requests a TTY. | [`cli.main`](../src/agport/cli.py) parses the global destination before local command handling. `run_cli` replaces the process. SSH controls the exit status. |
| `Client(remote=…)` | One JSON frame on stdin per `Client.call` to a fixed `agp _ssh_request` command. | `remote_request` checks the reply. `respond` reconstructs a local client with the requested scope and autostart setting. [`resolve_paths`](../src/agport/client.py) runs on the destination. `Session.spawn` keeps the same host. |

Keep the host with all session and turn identifiers. A timeout or disconnect can happen after dispatch. Never replay a mutation automatically. For a reproduction see the [SSH walkthrough](../README.md#run-agp-over-ssh). [`test_ssh.py`](../tests/test_ssh.py) puts an executable SSH fixture on PATH, passes commands through a shell and runs real AGP processes in a separate home.

## Which state lives where?

| Owner | State | Implication |
| --- | --- | --- |
| [`common.ensure_home`](../src/agport/common.py) | `AGP_HOME`, default `~/.agent-port`, private directory owned by the account | Use an isolated home for experiments. RPC data and the journal can contain sensitive text. |
| [`Store`](../src/agport/store.py) | `port.db` with sessions, settings, turns, events and per-turn charges | Use [read-only SQLite](storage.md) to investigate a live daemon. Constructing another `Store` runs migrations and restart recovery. |
| `Port` | Tasks, steering channels, workers, meters, locks and pending notifications | Observe `status.running` and `status.processes` separately. An idle process can still be resident. |
| Provider CLI | Authentication, transcript and native conversation ID | Resume needs the provider's own saved state as well as AGP's journal. |
| [`Endpoints`](../src/agport/endpoints.py) | Private `config.toml`, endpoint and MCP references | File definitions reload between turns. New environment exports require a new daemon process. |

`AGP_PARENT` identifies a scoped caller. The daemon checks visibility independently of which CLI flags or MCP tools are shown. Scoped callers can operate on descendants and submit their own progress report. Operator-only operations include native control, interactive terminal access and daemon retirement. Processes running as the same OS user share trust. See [MCP and skills](mcp_and_skills.md).

## Startup and upgrades

- `transport.start` launches the current interpreter's `-m agport.daemon` with the port directory as working directory and appends stdout and stderr to `daemon.log`. The winning process takes `lock`. A stale FIFO is recreated by the listener.
- `upgrade.request` lets an autostarting, unscoped client negotiate. A newer client can retire an idle older daemon. `Port.dispatch("retire")` checks the PID, versions, active tasks, registry work, cancellations and posts together. A watcher can retry when a busy daemon becomes idle. The legacy path fences the old FIFO before asking an older daemon to stop.
- `agp status` is passive. `agp start` negotiates startup. `agp stop` explicitly stops the daemon and interrupts active work. A same-version editable install can leave an older in-memory daemon serving a newer checkout.
- [`common.py`](../src/agport/common.py) bounds JSON frames at 16 MiB and long polls at 15 seconds. The transport's reply timeout is separate. A client-side wait deadline leaves the turn running.

## Where to test

[`test_upgrade.py`](../tests/test_upgrade.py) covers version order, legacy handoff, concurrent startup, pending upgrades and scoped clients. [`test_port.py`](../tests/test_port.py) covers large requests, concurrent senders and restart recovery. Use the [isolated development loop](development.md) to reproduce an RPC issue without changing a user's running port.
