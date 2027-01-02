# Diagnose before retrying

## A worker went quiet

1. Recover the exact ID and turn from the dispatch response. If the response was lost, check `agp ls --managed --json`, `agp show ID --json` and recent prompts in `agp logs ID --limit 8 --json` before resubmitting. A client disconnect or transport error can leave a successful dispatch running.
2. Use `agp wait ID --turn N --timeout 15 --json`. Exit 124 means the wait expired. Repeat the same wait. MCP may return `running` or `queued` on a short poll. Use `agp show ID --json` to check which turn is active.
3. Check for new events with `agp logs ID --after LAST_SEQ --limit 8 --json`. Compare with the last known progress, expected task duration, changed files and active children. A quiet tool call or a buffered transcript can be healthy. The session's `updated` field alone cannot show a stall.
4. If the job exceeds its agreed budget or clearly cannot progress, check that you control it and that the same turn is still active. `agp interrupt ID` targets whichever turn is running at that moment. Add `--tree` only when cancellation includes descendants. Collect the pinned outcome and inspect partial edits before giving a narrower recovery prompt.

## SSH cannot reach a port

Check `ssh -o BatchMode=yes HOST 'agp --version'` with the same destination. SSH must work without password or host confirmation prompts. Have the operator verify the host and key if authentication fails. Check the non-interactive shell's PATH and keep startup messages off stdout for JSON and MCP. For Python, use compatible AGP installs on both machines. Confirm the remote account and `AGP_HOME` with `agp -H HOST status --json`. This check is passive and can fail before the first daemon-backed command. Inspect the remote port after a disconnect before attempting another send.

## A correction has no visible effect

Match the `seq` from `send` to `steers` on the original turn. For `pending`, wait again. `delivered` means Codex acknowledged the active turn, Claude started or replayed the matching user message, or a Claude or Antigravity PTY hook returned the correction to the CLI. Check the answer and diff. For `unconfirmed` or `rejected`, read the journal before sending a fresh prompt. A missing acknowledgement can occur even if the provider received the correction. AGP retires an unconfirmed worker before reuse.

## A turn failed

For a quiet PTY turn, ask the operator to inspect `agp attach ID -i`. The provider may be waiting for approval or first-run setup. Completion uses Codex `notify` or Claude and Antigravity `Stop` hooks. Missing or disabled callbacks can leave a turn waiting even after output appears. Preserve partial work before interrupting. Check `native_id` before assuming the first turn can resume. Use a fresh `protocol` session if reliable callbacks are unavailable.

| Symptom | Action |
| --- | --- |
| Missing executable or directory | Verify the session's actual `cwd`, provider installation and daemon startup PATH. Run `agp providers --check --json` and inspect `reason`. |
| Gateway unavailable | For `missing_api_key`, check daemon startup variable names, key files and any `header_env` references. For `invalid_endpoint`, check TOML syntax and private file ownership and mode (0600). Profiles and files reload on the next turn. Keep secrets out of commands. |
| Provider unavailable | For `signed_out`, ask the operator to sign in through the provider CLI and recheck. For unknown status or a timeout, check the CLI version and status command in the daemon environment. Keep credentials out of prompts and logs. Readiness does not test inference, quota or model access. |
| Tool denied | Read recent `denied` events. Use permitted tools or report the blocked action. Headless provider permissions may differ from the interactive client. |
| MCP tool missing or denied | Check the alias and session filters. Preapproval cannot override filtering. Report a restriction to the operator. Strict Claude sessions exclude other configured servers and cannot spawn workers on providers without strict mode. |
| Missing tool output | Try `agp logs ID --detail full --json`. Check `data.truncated`, the turn limit and the backend. A running command may only report a final result. PTY hooks and older journals can lack tool detail. |
| Missing usage | Check the pinned turn with `wait`. Providers may omit fields, and a resumed session may lack an earlier counter for comparison. Treat absent counters as unknown. |
| `budget_exceeded` | Inspect the failed turn's `usage` and `show` for remaining shared funds. Check files before resuming. A shared overrun stops active workers in that subtree. Never start a replacement to evade the cap. |
| `budget_unavailable` | The provider omitted required counters. Missing shared usage can prevent further dispatch. Inspect the failed turn and report the gap to the operator. |
| Codex sandbox could not start | Inspect partial work and report the host error. Check Bubblewrap, user namespaces, Landlock and seccomp. AGP never escalates or replays the prompt. |
| Bypass unavailable | The operator must explicitly opt in at daemon startup on an isolated host. Changing a client's environment cannot update a running daemon. |
| PTY waiting in bypass mode | Check `agp attach ID -i` for first-run setup, sign-in or Claude workspace trust. After onboarding, agy receives session-only trust for the working directory. Claude skips the bypass warning. |
| Auto mode unconfirmed | Read `effective_permission_mode` and `permission_fallback` in `agp wait ID --turn N --json`. Check Claude model and settings or Antigravity sandbox availability. Antigravity 1.6.4 can report the tool preset alone. Its PTY can leave the mode `unknown`. Avoid resending a completed prompt. |
| Claude PTY pauses after `--add-dir` | A new directory can trigger a trust prompt. The operator can inspect it with `agp attach ID -i` and decide whether to grant access. |
| Assigned skill missing | Check `skills` and `skill_mode` with `agp show ID --json`. Verify the source still exists and the assigned name is unchanged. For plain Markdown, check the directory name and first paragraph. For Claude's native plugin use `/agp:NAME`. If the CLI lacks native support, create a session with `--skill-mode mcp`. Check the last turn before resending any work. |
| MCP server unavailable | Check `mcp` in `agp show ID --json`. Operators can check `agp mcp ls`, the executable on daemon PATH, startup credentials and provider permissions. Listing an alias does not test connectivity. Use `protocol` if the first Antigravity prompt needs MCP. |
| Provider rejected resume | Check native history and provider configuration. Preserve existing work. If the history is unavailable, create a new conversation with a concise verified handoff. |
| Maximum runtime exceeded | This turn ended as `interrupted`. Inspect partial changes and any running children. A longer wait timeout cannot extend the worker's limit. |
| Context unknown | The provider may have no recent usage record or the transcript tail may omit it. Read again after the next normal reply. |
| Compaction unconfirmed | Check that the session has enough history and inspect the pinned turn and recent events before retrying. Codex requires a completed compaction item and Claude a compaction boundary. |
| Unsupported effort or schema | Check `providers` and the selected model. Choose a supported effort or a simpler object schema. Invalid JSON or a schema mismatch fails the turn. |
| Unexpectedly empty diff | Check the worker's `cwd`, untracked files, committed changes and baseline. A fresh worktree excludes the caller's dirty files. |
| Limit reached | Check `agp status --json`. Wait for jobs to finish, reuse a worker, or close finished children. Excess requests are rejected immediately. Defaults allow 3 delegation levels, 8 open children per parent and 16 concurrent turns, including supervisors. These limits leave total spend uncapped. |
| Cannot see a session | Check the port, stable ID, parent scope and whether the name was released. Injected tools see descendants only. Keep the assigned scope. |
| Cannot close | Finish active turns and close open descendants from the leaves up. |

## Native sessions and daemon recovery

- If a new command fails after upgrading, check `agp status --json`. Use `agp start` to request an upgrade from an older or `legacy` daemon. While `upgrade_pending` is true the old daemon still handles requests. Let active turns finish. Check the original session and turn before resending anything.
- For missing native sessions, check host, OS account, `CODEX_HOME` and `CLAUDE_CONFIG_DIR` at daemon startup. Try `agp discover --all --json` for saved history. Open or unverifiable owners block adoption. Wait for release.
- An empty native page can indicate buffered output or missing history. Use the returned byte cursor to continue. If a transcript was truncated, inspect a fresh tail without a cursor.
- The daemon uses a private, user-owned `AGP_HOME` (default `~/.agent-port`, mode 0700). Check `agp status` and the private `daemon.log`. Most operator commands auto-start the daemon. A restart marks unfinished turns interrupted. Check for orphaned provider processes and partial work after a crash.
- `agp stop` interrupts all managed work on that port. Coordinate a restart with the operator if a startup environment change requires one. Keep logs, prompts and snapshots private.
