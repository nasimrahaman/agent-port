# Events, usage, budgets and context

[Guide index](llms.md) · [Storage](storage.md) · [Feature matrix](feature_matrix.md)

For a missing tool invocation, compare `agp logs ID --detail full --json` with the summary. For spending, compare the pinned turn's `usage` with the session budget from `agp show ID --json`. For context occupancy, inspect `agp context ID`.

## Follow an event

1. The [provider](providers.md) feeds [`TurnJournal`](../src/agport/journal.py). Its summary path reaches [`Port.record`](../src/agport/daemon.py). [`ProviderEvents.claude`, `codex` and `agy`](../src/agport/event_mapping.py) translate structured messages for the full view.
2. Match `tool_call` to `tool_output` by `call_id` within the turn. Preserve `parent_call_id` for nested calls. Output deltas, changes, errors, model usage and completion can arrive separately. `TurnJournal.finish` flushes pending output even when processing fails. A workspace `diff` cannot reconstruct that sequence.
3. [`Store.events`](../src/agport/store.py) pages by a global, increasing `seq` and exclusive `after`. Session and visibility filters leave gaps. `NULL` visibility is shared, including legacy rows. Summary tool rows and full detail rows can represent the same action. Avoid adding both as separate calls.
4. `TurnJournal.detail` sanitizes versioned data before writing. `AGP_EVENT_BYTES` defaults to 64 KiB, `AGP_TURN_EVENT_BYTES` to 1 MiB. A final `truncated` marker can replace an oversized remainder. Setting the turn limit to zero disables detail. `AGP_RAW_EVENTS=1` opts into extra provider payloads. Treat all journals as potentially sensitive.

## Turn usage and shared limits

[`Accounting.finish`](../src/agport/accounting.py) reconciles model events, provider results and cumulative totals. A resumed conversation may include prior work. For Codex and Claude, `Store.usage_totals` anchors to the preceding dispatched prompt. A cancelled queue reservation has no prompt. Missing baselines can produce `partial` usage. [Antigravity](../src/agport/agy.py) computes its own delta. `Store.turn` removes the internal cumulative baseline from the public turn record.

| Limit | Scope | Enforcement |
| --- | --- | --- |
| `max_tokens`, `max_cost_usd` | One turn | Check reported usage against the turn cap. Claude also gets the available USD allowance at launch. |
| `max_session_tokens`, `max_session_cost_usd` | Session and descendants across turns | Charge the turn once and check every containing capped subtree, including work by closed children. |
| `max_runtime` | Wall clock for one turn | `Port.drive` cancels the task on expiry. `wait --timeout` only limits the caller's wait. |

- For foreground `--continue`, assume prior history until the provider confirms a fresh conversation. Antigravity can use the full result when `num_turns` is one. On a resumed turn it sums the observed steps. Keep the streamed turn usage and terminal result in sync. [Foreground tests](../tests/test_foreground.py) exercise the exact cap and missing counters.
- [`Meter.available`](../src/agport/budgets.py) checks prior totals and the tightest remaining allowance. A queued prompt reserves no spend. Recheck on dispatch. USD limits require Claude. PTYs lack enforceable usage reporting.
- `Meter.observe` replaces the turn's last estimate via `Store.charge`. Claude separates cache tokens from ordinary input. Codex already includes them. Keep decimal USD precision in storage and comparisons. Provider reports can lag behind usage and permit overshoot.
- Exceeding a cap fails the turn with `budget_exceeded`. `Port.stop_over_budget` also cancels active participants under the breached shared cap. Reaching the exact shared cap blocks the next dispatch.
- `Meter.verify` rejects missing required readings with `budget_unavailable`. A shared charge starts unknown. Missing readings after a turn ends can block later work under that cap. Preserve unknown values through restart.

## Context and compaction

[`context.py`](../src/agport/context.py) computes snapshots of the last observed tokens in context and the window when known. `Port.run_turn` records measurements. `lookup` and `fill_missing` can consult provider transcripts. Missing measurements are normal. Never substitute cumulative spend for occupancy.

[`Port.compact`](../src/agport/daemon.py) needs an idle managed Codex or Claude exec/protocol session with a native ID. It starts a numbered `compact` operation through the normal dispatch path. Only Claude accepts extra instructions. Skip prompt output-schema validation on compaction and verify the next prompt still uses its schema.

**Test entry points.** Use [test_events.py](../tests/test_events.py) for mapping, nesting, redaction, truncation and resume baselines, [test_budgets.py](../tests/test_budgets.py) for concurrency and missing charges, and [test_context.py](../tests/test_context.py) for transcript fallback and compaction.
