# Read CLI and MCP results

Use `--json` after the CLI subcommand. Read stdout as one JSON value except for the streaming commands below. Times are Unix seconds. Preserve IDs as strings. Treat extra fields as optional.

## User-level skill links

`agp skill status --json` returns `action`, `source` (the bundled directory) and `providers` keyed by provider. Each entry gives `detected` (CLI on PATH), `path`, `status`, `target` (raw symlink target or null) and `changed`. Possible states are `installed`, `missing`, `conflict`, `broken` and `error`. Install and uninstall use the same schema with the resulting state. Check per-provider `error` on exit 1. Other providers may have succeeded. If auto-detection finds no CLI, install returns a top-level `error`.

## Foreground results

`run --json` returns one terminal object. `run --stream-json` emits version 1 records with `type` equal to `kind`, per-invocation `seq` and Unix `at`. Consume `message.text` and structured `data` such as `tool_call` and `tool_output` by `call_id`. Journal byte limits do not truncate this stream. Treat the payloads as sensitive.

AGP discards short bursts of plain-text provider diagnostics. A malformed JSON object or excessive non-JSON output fails the turn. If you wrap a provider CLI, send diagnostics to stderr.

The terminal object has `type="result"`, `provider`, `native_id` when known, `status` (`completed`, `failed` or `interrupted`), `is_error`, `exit_code`, `result` (answer or diagnostic), `error` and `usage`. Schema-constrained successes include `structured_output`. Read `usage.total_tokens` for this turn. Resumed usage may be `partial` and missing counts are unknown. Exit 124 here means the worker was interrupted. Only a managed wait timeout leaves a turn running.

## Managed records

| Operation | JSON result |
| --- | --- |
| `new` without `--wait` and `show`, `adopt`, `interrupt`, `close` | Session object. Save `id` and `turn` on dispatch. The optional `queued` count excludes the current turn. |
| Managed `send` without `--wait` | Inspect `action`. For `started`, read the session object with its new `turn`. For `steered`, `rejected` or `queued`, see below. |
| Steering, including `send --steer` and MCP `steer` | `id`, active `turn`, `action` (`steered` or `rejected`), `seq` and `delivery`. A provider rejection includes `error` and exits 1. |
| Queueing, including `send --queue` and MCP `queue` | `id`, reserved `turn` and `action="queued"`. If idle, the turn starts immediately with `action="started"`. |
| `mcp ls`, standalone MCP `list_mcp` | Each record has `name`, `transport` (`stdio` or `http`), `approve_tools` (boolean or list of tool names) and optional `allowed_tools` and `denied_tools`. `mcp add` and `mcp remove` return one record. Check `show` for `mcp`, `strict_mcp`, `allowed_mcp_tools` and `denied_mcp_tools` when set. |
| `ls` | Array of managed sessions followed by native records for operators. Use `--managed` for managed records only. Add `--all` to include closed managed sessions. |
| `wait`, `new --wait`, `send --wait`, `compact --wait` | Turn object. Save `session` and `turn`. |
| `compact` | Session object. Wait for the returned turn with `operation="compact"`. |
| `context` | Session ID and latest occupancy estimate. See the fields below. |
| `logs`, MCP `events` | Array of events, oldest first within the page. |
| `attach`, `inspect --follow` | One JSON event per line. |
| `diff` | String with short Git status and tracked diff against HEAD. Truncated after 250,000 characters. |
| `providers` | Object keyed by provider. Each has `default`, `installed` and `backends`. Each backend reports `persistent`, `interactive`, `structured_events`, `resume`, `steer`, `queue`, `session_options`, `permission_modes`, `default_permission_mode` (`auto` or null for echo), `effort_levels` and `turn_effort`. Levels and modes describe the adapter. Provider support varies. |
| `providers --check` | Adds `auth_mode` (`login`, `api_key`, `adc`, `unknown`), `endpoint` (host or null), `version` (string or null), `authenticated` (true, false for signed out, null for unknown or inapplicable), `ready` (boolean) and `reason` (null when ready, else `missing_cli`, `missing_api_key`, `invalid_endpoint`, `signed_out`, `auth_unknown`, `version_unknown` or `timeout`). Exit 0 means the report succeeded. Key presence can give `ready=true` with `authenticated=null`. No inference is attempted. Echo is always ready. |
| `status`, `start` | Object with `client_version`, `daemon_version` (`legacy` through 0.3.1), boolean `upgrade_pending`, daemon `pid`, active turn count `running`, resident process count `processes` if available, `home`, `max_depth`, `max_children`, `max_jobs`. |
| `prime` | Object with `topic` (null for the guide), `topics` and Markdown `text`. With `--path` only `path` is returned. |

A managed session looks like this immediately after dispatch.

```json
{
  "id": "abc123def456", "name": "review", "parent": null,
  "provider": "echo", "backend": "exec", "model": null, "cwd": "/tmp/project",
  "branch": null, "native_id": null, "created": 1750000000.1,
  "closed": null, "turn": 1, "status": "running", "updated": 1750000000.2
}
```

The stable `id` survives closing. A name can be reused. `turn` starts at 0 before the first prompt. `updated` reflects lifecycle changes and may stay constant while tools run. Session status is `idle`, `closed` or the latest turn status. Managed `show` and `ls` rows include `pid`, which is null when no provider process is resident.

```json
{
  "session": "abc123def456", "turn": 1, "prompt": "hello",
  "status": "completed", "answer": "hello", "error": null,
  "started": 1750000000.2, "finished": 1750000000.3
}
```

`show` includes configured `effort`, `instructions`, `skills`, `skill_mode`, `output_schema`, `max_runtime`, `max_children` and `add_dirs` at the top level. Each `skills` entry has a `name`, `description` and absolute directory `path`. The session's `skill_mode` is `native` or `mcp` when skills are assigned. These settings are omitted from `ls`. A turn's `effort` is the requested override or session default, null for provider choice. For completed schema turns, `output` contains the validated object and `answer` its JSON text. Python `Session.wait` returns the text and `Client.wait` returns the record.

Managed Claude, Codex and Antigravity turns expose `usage` when the provider supplies counters. Use this aggregate for one turn, even if a steering request caused multiple model calls. Absent fields are unknown. See the usage fields below.

Read `answer` on `completed` and `error` on `failed` or `interrupted`. An MCP wait can also return `queued` or `running`, with null answer, error and finish time. Repeat on the same pair. The managed journal's `completed` event may have empty text. Use `wait` to retrieve the answer.

For a corrected turn, `steers` is an array of `{seq, delivery}` records. A `steer` event holds the correction text. Its `seq` appears as the text of the corresponding `steer_delivered`, `steer_rejected` or `steer_unconfirmed` event. Until then delivery is `pending`. A `queued` event records a reservation. The `prompt` event marks actual dispatch.

## Managed events, version 1

`logs`, read-only `attach`, Python `Session.events()` and MCP `events` default to `summary`. Each event has this shape.

```json
[{"seq": 42, "session": "abc123def456", "turn": 1, "at": 1750000000.25, "kind": "message", "text": "hello"}]
```

Event kinds include `created`, `adopted`, `prompt`, `native`, `effort_default` (Codex resume settings), `tool`, `denied`, `message`, terminal turn statuses and `closed`. Managed sequence numbers are shared across sessions. Use the last returned `seq` as the next exclusive `after` for that session. An empty page leaves the cursor unchanged. Limits are 1–500. Size limits may shorten pages.

Use `--detail full` or `detail="full"` for structured events. Each row keeps the envelope and adds `data.version`, currently `1`. Structured rows can have empty `text`. Summary tool names and Antigravity's metadata-only `tool_output` give way to the richer events. Old journals keep their original events and cursors. Sequence numbers can have gaps. Keep a cursor per session and view. Read `logs --after 0` to start at the beginning.

```jsonl
{"seq":43,"session":"abc123def456","turn":1,"at":1750000001,"kind":"tool_call","text":"","data":{"version":1,"call_id":"c1","name":"Bash","kind":"shell","input":{"command":"pytest -q"}}}
{"seq":45,"session":"abc123def456","turn":1,"at":1750000002,"kind":"tool_output","text":"","data":{"version":1,"call_id":"c1","output":"1 failed","is_error":true,"exit_code":1}}
```

| Event `kind` | Fields in `data` besides `version` |
| --- | --- |
| `prompt`, `message` | `role` (`user` or `assistant`) and `text`. |
| `tool_call` | `call_id`, provider `name`, optional MCP `server`, `input` (JSON value) and `kind` (`shell`, `read`, `write`, `edit`, `search`, `web`, `mcp`, `agent` or `other`). |
| `tool_output_delta` | `call_id` and an `output` fragment. Codex protocol can emit these while a tool runs. Deltas may be incomplete. |
| `tool_output` | `call_id`, final `output` (JSON value or null), `is_error` and optional `exit_code` and `error`. Use the final output in preference to concatenating deltas. |
| `file_change` | `call_id`, `path`, `change` (`add`, `update` or `delete`) and optional provider `diff`. A successful edit or write can supply the path when no patch is available. Verify the working tree with `diff`. |
| `plan`, `todo` | `items` in provider format. Claude `TodoWrite` and Antigravity `update_steps` also include `call_id`. |
| `usage` | `scope` is `model` for a reported model call or `turn` for the aggregate. See below. |
| `truncated` | `truncated: true` and `reason: "turn_limit"`. Further detail for this turn is omitted. |

Match calls and results by `(session, turn, call_id)`. IDs can repeat across turns. `parent_call_id` links nested activity to the parent tool where reported. A provider may supply both halves at completion. Interrupted calls may lack a result. PTY hooks, native `inspect` and pre-upgrade rows have no reconstructed tool payloads.

Providers can omit details. For example, Antigravity can return a byte count for `read_file` and only a path for `edit_file`. Codex exec can report a file change without a diff. Use `agp diff ID` to verify tracked changes.

### Usage fields

Use `wait --json` or `Client.wait` for the turn's `usage`. Never add model events to the turn aggregate. Available fields include `model`, `input_tokens`, `output_tokens`, `cached_tokens`, `cache_write_tokens`, `reasoning_tokens`, `total_tokens`, `num_turns` and `cost_usd`. Cache and reasoning counts can overlap other counters depending on the provider. Use `context` for window occupancy.

- Claude model events are marked `partial` because streamed messages can carry preliminary token counts. The turn uses result counters and differences in reported cumulative cost.
- Codex protocol reports individual requests and cumulative totals. Exec can supply only totals. AGP subtracts the previous turn's counters across restarts. A missing baseline after adoption or interruption can yield `partial: true` with only observed counts.
- Antigravity retains `cache_read_tokens`, `thinking_tokens` and `duration_seconds` on the turn. Full usage events also expose `cached_tokens`. Antigravity falls back to observed steps if earlier counters are unavailable. Some usage events retain `cumulative` in their legacy JSON `text` for resumption. Read `data` for the current scope.

### Budgets

On `providers`, `backends[backend].budget_enforcement` maps supported units to the available checks. For `tokens`, `model` means reported model steps, `model_estimate` includes provisional Claude counts and `turn_end` means retrospective enforcement. Claude's `cost_usd` uses `native` enforcement plus reported cost. An empty object means the backend has no budget controls.

`show` includes configured limits. For cumulative limits, `budget.tokens` and `budget.cost_usd` contain `used`, `limit` and `remaining`. Usage includes closed descendants and survives daemon restarts. Remaining is bounded by the tightest ancestor and may be null if a report was missing. A shared limit persists across turns even when detailed logging is disabled. Read `usage` on `wait` for the specific turn, including failures.

### Size and privacy

Tool input and output are untrusted and may contain sensitive text. The local plaintext journal stores normalized detail even when reading summaries. The daemon defaults to 64 KiB per detail payload (`AGP_EVENT_BYTES`) and 1 MiB per turn (`AGP_TURN_EVENT_BYTES`). Zero for the turn limit disables tool payload storage. Summary records and aggregate usage are independent of this budget.

`AGP_RAW_EVENTS=1` requests a redacted `raw` source event, block or tool object where supported. Raw data is dropped first. `data.truncated: true` means a field may be missing or replaced by a text preview. Treat previews as incomplete, including any JSON fragments. A turn-level marker stops further detail. Existing redaction cannot detect arbitrary secrets in files or tool output.

## Permission modes

`permission_mode` is the requested session setting. For `auto`, `workspace` and `bypass`, `wait` reports `effective_permission_mode` for the specified turn. `show`, `ls` and `overview` give the latest observation. `unknown` means unverified. A confirmed fallback includes `permission_fallback` and triggers attention even if the answer succeeded. A `permission` event stores the observation as JSON in `text`. A new worker must confirm the mode again.

## Context usage

`context` returns `session`, `used_tokens`, `window_tokens`, `remaining_tokens`, `used_percent`, `estimated`, `observed_at` (Unix seconds), `source` and an optional managed `turn`. Missing counts are null. Managed records and overview rows can include this reading under `context` without the session ID. Check whether it predates the latest turn.

`agy_usage` estimates occupancy from the latest model step with an unknown window. `codex_usage` uses the latest request. `claude_usage` includes cached input and output from the main assistant response, with the model's full window when known. `claude_context` uses a structured /context report and its effective window. `compaction` uses the post-compaction count when available. The provider can compact before the full window fills. These values do not measure total spend.

Backend capabilities include `context`, `compact` and `compact_instructions`. A confirmed summary emits a `compacted` event. A successful manual compaction turn has `operation="compact"` and a plain-text answer even on sessions configured for structured output.

## Overview and progress

`overview` returns `total`, `counts` by state, `attention` (count), `sessions` and `next_offset` (null on the final page). Counts cover all matches after filtering. Each row gives `id`, `provider`, `source`, underlying `status`, summary `state`, `basis` and `updated`. Check optional `name`, `parent`, `cwd`, `turn`, `prompt`, `latest` (kind and text), `report` (state, summary and at), `denied` and `attention` (reason). A row marked `truncated` needs a larger byte budget for detail.

- Managed `basis=turn` uses the latest turn. `completed` means the turn returned successfully. `basis=report` means the worker reported `blocked` or `needs-input`, or reported `done` and the turn succeeded. Check `status` before sending. Failures and interruptions take priority. Permission denials are also flagged for review. A new turn clears the displayed report. Idle and closed sessions use `basis=session`.
- Native `basis=provider` uses Claude's or Antigravity's `provider_state`. `basis=transcript` uses a recorded Codex `signal` such as `task_complete`. `basis=registration` gives no turn outcome. `history=tail` means only the last 256 KiB were checked. `history=unavailable` means no readable file. A missing preview does not imply inactivity. Use `inspect` for context.
- `report` returns `id`, `turn` and `state`. Journal events of kind `report` carry the state and summary as JSON in `text`. Retrieve the actual managed result with `wait` using the pinned ID and turn.

## Search results

`search` returns an array, empty when there are no matches. Each hit has `id`, `name` (nullable), `provider`, `cwd`, `status`, `at` (Unix seconds), `kind` (`prompt`, `steer` or `message`), `snippet`, `source`, `ref`, `after` and `turn`. Each conversation appears once. Use `id` to identify the session, including its current managed owner after adoption.

- For `source=managed`, use `ref` as the session ID and `after` as the exclusive event cursor for `logs` or MCP `events`. The hit includes the managed turn number.
- For `source=native`, pass `ref` and the byte cursor `after` to `inspect`. The turn is null. A pre-adoption hit can have a different `id` and `ref`. Native timestamps fall back to file modification time when missing.

## Native records

- `discover` returns an array. Each record has `id` (provider-prefixed), `native_id`, `provider`, `status` (`open`, `unverified`, `saved`), `provider_state`, `kind`, `cwd`, `updated`, `has_history` and `adoptable`. Some metadata may be unavailable.
- `inspect` returns `session` (native record), `events` (each with `seq`, `at`, `kind`, `text`) and `cursor`. Pass the page's `cursor` to `--after` even if events were filtered out. Antigravity uses step cursors. Codex and Claude use byte offsets. In follow mode each event's `seq` is its cursor.
- Sending to a saved native ID returns the managed session with its new `id`, original `native_id` and managed `turn`. With `--wait` it returns the turn record. Use the managed ID for `wait`, `logs` and `interrupt`.
- Live Codex `send` and `interrupt` return `id`, `action` (`started`, `steered` or `interrupted`) and `turn_id`. Pass the ID to `wait` with `--turn-id`.
- External `wait` returns `session`, null `turn`, optional native `turn_id`, `status`, `answer` and `error`. Terminal results include `evidence` (such as `task_complete`, `turn_aborted`, `end_turn` or `busy_to_idle`) and `attribution` (`turn_id` for an identified turn, `observed` for transcript observation or `inferred` for a Claude post). Live `send --wait` also retains the transport acknowledgement.
- Native MCP `wait` returns `running` while pending. CLI native waits exit 124 with `status=timeout` in JSON. Continue observing from the `after` byte position and any `turn_id` without resending. A cursor alone cannot attribute a reply to your post.
- Claude records include `live_transports`, the registered transports (`inbox`, `tmux` or neither). Availability is checked again on send. Live Claude `send` returns `id`, `action: posted`, `transport` and `confirmed: false`. There is no turn ID or delivery receipt. Check for a reply in `inspect` or the original session.

## Outcomes

CLI waits exit 0 on completion, 1 on failure or interruption and 124 when the wait deadline expires. Runtime errors with `--json` generally produce `{"error":"..."}`. A failed turn returns the full turn object. Invalid CLI syntax exits 2 with usage on stderr.

For MCP, check `isError` first. Tool errors return explanatory text. Successful `prime` calls return Markdown and `read_skill` returns file text. Other successful tools encode JSON in `content[0].text`. MCP `wait` omits the prompt and accepts an integer timeout of 0–15 seconds. Always check the turn's own status even when the tool call succeeded.
