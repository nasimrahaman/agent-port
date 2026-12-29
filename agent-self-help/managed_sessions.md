# Managed sessions

[Guide index](llms.md) · [Request flow](architecture.md) · [Native sessions](native_sessions.md)

Start here if a turn ran twice, the wrong answer came back, a child acquired unexpected options or a queue stalled. Keep the **session ID**, **AGP turn number** and **provider's native IDs** distinct. A follow-up can have a turn number before a process starts.

## Creation and delegation

- [`Client.create` and `Session.spawn`](../src/agport/client.py) assemble requests. [`Port.dispatch` and `Port.create`](../src/agport/daemon.py) serialize registry changes, resolve the backend, check the parent and apply [`validate_options`](../src/agport/options.py) and [`Endpoints.validate`](../src/agport/endpoints.py). Validate before creating files and durable rows.
- IDs are 12 lowercase hex characters. Names are unique among open sessions and cannot look like IDs. Use IDs in persistent references. A name can be reused after close.
- `AGP_MAX_DEPTH`, `AGP_MAX_CHILDREN` and `AGP_MAX_JOBS` limit depth, open direct children and concurrent turns separately. `max_children=0` disables further spawning. The injected AGP server still supports progress reports.
- `no_agp_tools=True` also omits that server and the delegation hint. The worker keeps `AGP_PARENT` for command scope.
- `--worktree` creates branch `agp/<id>` at `HEAD` in `AGP_HOME/worktrees/<id>`. Creation with a prompt reserves a job slot while Git runs. Close leaves the checkout and branch intact. `diff` combines current Git status and tracked changes against `HEAD`. Other writers in a shared workspace contribute to that output.

### What a child inherits

The parent is the caller's scope. A child can select a different provider or backend, so validate the resulting options against the [target backend](feature_matrix.md).

| Setting | When omitted | What the child can request |
| --- | --- | --- |
| Workspace | Parent's working directory | A worktree from that repository. An explicit `cwd` is rejected. |
| Extra directories | No extra grants | A subset of the parent's `add_dirs`. |
| Model, effort, instructions, output schema | Child's own defaults | Any valid choice for the target. |
| Runtime, child and [spending limits](events_and_budgets.md) | Parent's configured caps | Equal or tighter caps. An inherited USD cap requires Claude exec or protocol. |
| [Permission mode](permissions_and_endpoints.md) | Same mode on the same provider. A different coding provider uses AGP's default. | No mode change. Antigravity-specific grants are checked in [`agy.validate`](../src/agport/agy.py). |
| Claude built-in tools | A Claude child inherits a Claude parent's allow and deny lists. | The child cannot change an inherited list. MCP access is configured separately. |
| Endpoint | Same-provider explicit selection carries over | Another named profile requires a grant. Cross-provider defaults require explicit selection and a grant. |
| [Skills and named MCP servers](mcp_and_skills.md) | No assignments | A subset by name. Skill mode and tool restrictions carry over. A strict parent always requires strict children. |

## Trace a launch option

| Input | Check |
| --- | --- |
| `-C` and `--add-dir` | [`resolve_paths`](../src/agport/client.py) expands paths on the destination before local RPC. A child can request only extra directories granted to its parent. [`providers.launch`](../src/agport/providers.py) rechecks that each canonical directory still exists. |
| `--model` and `--effort` | `Port.create` checks the model identifier's syntax. [`check_effort`](../src/agport/options.py) checks the provider's declared levels. The installed model can reject an otherwise valid level. A turn override leaves the stored session default unchanged. |
| `--instructions` | Session settings carry standing instructions separately from the turn prompt. Look for each provider's instruction channel in [the launch path](providers.md). |
| `--output-schema` | [`cli.read_schema`](../src/agport/cli.py) loads a file. The API takes an object. [`_validate_schema` and `validate_answer`](../src/agport/options.py) enforce an object schema, a 64 KiB schema limit, local references and Draft 2020-12 validation. |

Use [test_options.py](../tests/test_options.py) to check these contracts and [storage](storage.md) to trace how the effective turn settings differ from the saved defaults.

## Which turn gets the message?

For managed coding sessions, [`Port.dispatch`](../src/agport/daemon.py) decides once against current state. Passing `--turn N` as a send guard requires that exact turn to be running.

| Send | Idle | Running |
| --- | --- | --- |
| Plain | Start | Steer an open channel, otherwise queue |
| With a valid one-turn effort | Start | Queue |
| `--steer` | Reject | Require an active prompt with steering support |
| `--queue` | Start | Reserve a new numbered turn at the tail |
| `--new-turn` | Start | Reject |

A steering request belongs to the current AGP turn. [`Steering`](../src/agport/steering.py) tracks corrections and receipts. See [PTY steering](../src/agport/pty_steering.py) for interactive processes. An unconfirmed receipt can mean the provider saw the prompt. Never automatically resubmit it as a new turn. See the [matrix](feature_matrix.md) for supported combinations.

## Start, complete and recover

1. `Port.send` checks prompt bounds, permissions, [budget availability](events_and_budgets.md) and capacity. [`Store.start`](../src/agport/store.py) records a running turn, including the effective effort and operation. `Port` registers the channel, meter and asyncio task before returning.
2. `Port.drive` sets the runtime deadline and awaits `run_turn`. The [worker](providers.md) streams events. The journal and meter finish before a successful `Store.finish`. Turn outcomes are `completed`, `failed` or `interrupted`.
3. `Store.enqueue` reserves up to 32 pending turns per session. A successful turn hands its job slot to the next consecutive turn without yielding. The daemon rereads the session for the latest native ID and rechecks eligibility. A failed start, interruption or unsuccessful predecessor cancels pending work.
4. The task's done callback handles cancellation before `drive` even begins. Restart recovery in `Store` marks unfinished work interrupted. Check both paths when adding a terminal status.
5. `interrupt --tree` cancels across descendants. Close idle sessions from the leaves upwards. Closing releases the resident worker and retains the journal.

## Waiting safely

[`Session.send`, `steer` and `queue`](../src/agport/client.py) pin the target number on that handle. Save the number explicitly if multiple callers reuse a handle. `Session.wait` returns answer text and raises `TurnError` with `.turn` for unsuccessful outcomes. `Client.wait` returns the full record, including parsed `output` for a completed schema-constrained prompt. A wait timeout leaves work running.

**Regression checks.** Start in [test_port.py](../tests/test_port.py) for `test_wait_pins_turn`, `test_recursive_scope_and_limits`, `test_worktree` and `test_exactly_one_concurrent_sender_wins`. [test_steering.py](../tests/test_steering.py) covers FIFO order, early results, ambiguous delivery, queue cancellation and recovery. Exercise both an idle and a busy caller when changing dispatch.
