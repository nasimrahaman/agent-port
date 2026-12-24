# Read CLI and MCP results

Use `--json` after the CLI subcommand. Read stdout as one JSON value except for the streaming commands below. Times are Unix seconds. Preserve IDs as strings. Treat extra fields as optional.

## User-level skill links

`agp skill status --json` returns `action`, `source` (the bundled directory) and `providers` keyed by provider. Each entry gives `detected` (CLI on PATH), `path`, `status`, `target` (raw symlink target or null) and `changed`. Possible states are `installed`, `missing`, `conflict`, `broken` and `error`. Install and uninstall use the same schema with the resulting state. Check per-provider `error` on exit 1. Other providers may have succeeded. If auto-detection finds no CLI, install returns a top-level `error`.

## Managed records

| Operation | JSON result |
| --- | --- |
| `new` without `--wait` and `show`, `adopt`, `interrupt`, `close` | Session object. Save `id` and `turn` on dispatch. The optional `queued` count excludes the current turn. |
| Managed `send` without `--wait` | Inspect `action`. For `started`, read the session object with its new `turn`. For `steered`, `rejected` or `queued`, see below. |
| Steering, including `send --steer` and MCP `steer` | `id`, active `turn`, `action` (`steered` or `rejected`), `seq` and `delivery`. A provider rejection includes `error` and exits 1. |
| Queueing, including `send --queue` and MCP `queue` | `id`, reserved `turn` and `action="queued"`. If idle, the turn starts immediately with `action="started"`. |
| `mcp ls`, standalone MCP `list_mcp` | Array of `name`, `transport` (`stdio` or `http`) and `approve_tools` (boolean) records. `mcp add` and `mcp remove` return one record. Assigned alias names appear in `show` as `mcp`. |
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

Antigravity turns expose per-turn `usage` when available. `usage` events also carry provider `cumulative` totals. `tool_output` records completion metadata and omits tool payloads.

Read `answer` on `completed` and `error` on `failed` or `interrupted`. An MCP wait can also return `queued` or `running`, with null answer, error and finish time. Repeat on the same pair. The managed journal's `completed` event may have empty text. Use `wait` to retrieve the answer.

For a corrected turn, `steers` is an array of `{seq, delivery}` records. A `steer` event holds the correction text. Its `seq` appears as the text of the corresponding `steer_delivered`, `steer_rejected` or `steer_unconfirmed` event. Until then delivery is `pending`. A `queued` event records a reservation. The `prompt` event marks actual dispatch.

```json
[{"seq": 42, "session": "abc123def456", "turn": 1, "at": 1750000000.25, "kind": "message", "text": "hello"}]
```

Event kinds include `created`, `adopted`, `prompt`, `native`, `effort_default` (Codex resume settings), `tool`, `denied`, `message`, terminal turn statuses and `closed`. Managed sequence numbers are shared across sessions. Use the last returned `seq` as the next exclusive `after` for that session. An empty page leaves the cursor unchanged. Limits are 1–500. Size limits may shorten pages.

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
