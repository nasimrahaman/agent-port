# agent-port

**tmux for coding agents.** Start a session, give it work, disconnect, and collect
the answer from a different process. Agents can do the same for their own children.

`agp` is a local Python daemon with a CLI, a Python client, a stdio MCP server,
and a read-only dashboard. It runs Claude Code, Codex and Antigravity (`agy`)
through their native interfaces. The standard installation includes `websockets` for live Codex control.
Use [SSH](#run-agp-over-ssh) to supervise a port on another machine.
Use [`agp run`](#run-one-turn-in-the-foreground) when your application owns the
process lifetime and needs a fresh environment for each turn.

## Try it in a minute

Use Python 3.10+ on a POSIX host with named pipes, file locks, and process groups.
Development and testing have been on Linux. Install and import `agport` in
Python. Use `agp` on the command line.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install agport
agp prime

agp new echo -n scout -p "hello from another process"
agp wait scout
agp send scout "second turn" --wait
agp logs scout
agp close scout
```

To make the bundled skill available across projects, run
[`agp skill install`](#give-an-agent-the-operating-guide) once from the
Python environment you plan to keep.

### Upgrading to 0.4.5

Version 0.4.5 fixes token accounting for `agp run agy --continue`. Earlier
turns no longer count against the current turn's budget. Foreground Codex
exec resumes now report per-call usage even without a token cap.

Use `--builtin-tools` to select Claude built-ins and `--approve-tool` to
preapprove a Claude tool or an Antigravity rule. Existing flags keep their
behavior. Check `agp providers --json` for `allowed_tools_effect` and
`workspace_policy`.

Version 0.4.4 adds `agp run codex --continue` and Python `continue_session=True`
on both `exec` and `protocol`. Codex resumes the latest conversation in the
working directory or starts a new one if none match. Foreground Codex runs
with `--continue` or `--resume` now check `--max-tokens` against the current
turn's usage.

Version 0.4.3 lets `agp run` and managed sessions tolerate stray warnings
on provider stdout with `exec` and `protocol`. Malformed JSON objects still
fail the turn, including during a Claude steering follow-up.

Version 0.4.2 added [`agp run`](#run-one-turn-in-the-foreground), `agport.run`
and `agport.arun` for one foreground turn without a daemon. Each run can use
fresh credentials, stream JSON events and resume a native conversation.
You can also select Claude's built-in tools with `--tools` and omit AGP's
delegation tools from managed sessions with `agp new --no-agp-tools`.

Version 0.4.1 added [SSH access](#run-agp-over-ssh) from the CLI and Python,
[turn and session budgets](#limit-token-use-and-cost), and
[MCP tool filters, approvals and custom headers](#choose-which-servers-and-tools-a-worker-can-use).
For `Client(remote="hetzner")`, upgrade `agport` on both machines.

Version 0.4.0 added [Antigravity](#antigravity-cli), [API gateways](#api-gateways-and-keys),
per-session [skills](#assign-skills-to-one-session) and [MCP servers](#assign-mcp-servers).
If you're upgrading from 0.3.x or earlier, check these changes to supervisor behavior.

- New and adopted coding sessions request [automatic permission review](#automatic-permission-review).
  Use `--permission-mode default` to keep the provider's policy.
- On a busy managed coding session, [`agp send`](#steer-a-running-session-or-queue-a-follow-up)
  steers when supported and otherwise queues a follow-up. Use `--new-turn` to require an idle session.
- The daemon saves bounded tool inputs and outputs in the local plaintext journal.
  Set `AGP_TURN_EVENT_BYTES=0` before the daemon upgrade to omit tool payloads.
  Use [`agp logs ID --detail full --json`](#inspect-tool-calls-and-usage) for structured events
  and `agp wait ID --json` for turn usage.

Run `python -m pip install --upgrade agport`, then use
`agp overview --json` or another daemon-backed operator command.
AGP reuses an equal or newer daemon and replaces an older one when idle.
If managed turns are running, the old daemon keeps serving commands. A
background helper waits for all turns to finish and upgrades it automatically,
even if the initiating CLI has exited. Features added since the old daemon
started may be unavailable until the upgrade finishes. Once upgraded, run
`agp providers --check --json` to see readiness and supported session settings.

`agp status --json` reports `client_version`, `daemon_version` and
`upgrade_pending` without starting or replacing the daemon. Versions through
0.3.1 report no version and appear as `legacy`. Use `agp start` to trigger
the check explicitly. Child agents and Python clients with `autostart=False`
cannot trigger upgrades. A replacement inherits the upgrading client's startup
environment. Session IDs, turns and answers survive. Idle provider processes
close and resume on demand.

The first session starts the daemon. The built-in `echo` provider returns its input
locally so you can test the whole path without signing in or spending tokens.
From a source checkout, run `python examples/supervise.py` for an offline
parent and two children.

For real work, install the provider CLI on your PATH and use a project you trust.
Sign in through the CLI or [configure an API gateway](#api-gateways-and-keys).
Use a private key file for rotation while the daemon runs. Changes to exported
environment variables require restarting the daemon. Wait for active turns to
finish before running `agp stop`.

```sh
agp new codex -n reviewer -C . -p "Read the diff. Which change is most likely to break callers?"
agp ls
agp wait reviewer --timeout 120
agp send reviewer "Suggest a small regression test." --wait

# Independent checkout of committed HEAD
agp new claude -n tests --worktree -p "Add a regression test for the last commit."
agp attach tests                 # Ctrl-C detaches without interrupting
agp diff tests
```

A session has a stable ID, an optional name, a workspace, and numbered turns.
`new` and `send` normally return the ID immediately. The next send resumes
the provider conversation. Only one turn can run per session. Different
sessions run concurrently.

## Run one turn in the foreground

`agp run` starts a provider in the caller's environment, streams or prints its
answer and exits. It creates no managed session, daemon, journal or AGP MCP
server. Use this inside a sandbox or job runner. The caller owns cancellation,
serialization of turns and storage of the native ID.

```sh
printf '%s' 'Check the input files' | agp run claude -p - --stream-json \
  --tools Read,Bash --strict-mcp --max-cost-usd 0.50 --max-runtime 300
agp run codex -p 'Summarize the failing tests' --ephemeral --json
agp run agy -p 'Summarize the project' --json
```

Use `-C DIR` and select the model or effort independently on each call.
`exec` and `protocol` use the same defaults as managed sessions. Both release
the process after one turn. For sensitive prompts use `-p -` and avoid agy
`exec`, which passes the prompt to the provider as a process argument.

```python
from agport import run

first = run("claude", "Review the changes", allowed_tools=["Read", "Bash"])
if first["is_error"] or not first["native_id"]:
    raise RuntimeError(first["error"] or "Missing native session ID")
followup = run("claude", "Which file should I start with?", resume=first["native_id"])
print(followup["result"])
```

- For async applications use `await agport.arun(provider, prompt, ...)`. Both
  APIs accept a synchronous `on_event(dict)` callback and return the final
  result object. Cancelling the coroutine stops the worker and propagates
  `CancelledError`. The CLI handles SIGINT, SIGTERM and SIGHUP. A runtime
  limit interrupts the process and exits 124.
- `--json` prints the terminal object. `--stream-json` flushes one JSON object
  per line with `type`, `kind`, `seq` and `at`. Read `tool_call` and `tool_output`
  payloads from `data` and match `call_id`. The last event has `type="result"`,
  `status`, `is_error`, `result` (text), `error`, `exit_code`, `native_id` and
  `usage`. Check status even on JSON output. `--output-schema FILE` adds the
  validated object under `structured_output` on success. `usage.total_tokens`
  counts this turn when the provider supplies enough data. A resumed turn can
  have `partial=true` when AGP can count only observed model calls. Missing
  counts are unknown. A token cap requires a reading.
- Run `agp run PROVIDER --resume NATIVE_ID -p "follow up"` with the same
  account and workspace. Only resume a conversation you own with no other
  writer. Prefer an explicit ID when several conversations share a directory.
- Codex, Claude and agy accept `--continue` (Python `continue_session=True`).
  For example, `agp run codex -C ./project --continue -p "What remains?"`
  uses the most recently updated conversation in that directory, including
  conversations started outside AGP. Codex starts a new thread if none match.
  Use the same Codex home across calls so the history is available.
  For `--continue` and `--resume`, Codex `exec` runs a one-shot app-server
  to obtain per-call usage. The worker exits after the turn.
- `--no-session-persistence` (alias `--ephemeral`, Python `persist_session=False`)
  works on Claude exec and new Codex threads. Discard IDs from ephemeral runs.
  Antigravity rejects this option. Providers can maintain other files or logs.
- Each run re-reads the environment and endpoint configuration. Python `env`
  overlays strings or unsets names with `None` without changing `os.environ`.
  Other providers' API keys are filtered unless explicitly supplied in `env`
  or selected with `--pass-env OPENAI_API_KEY`. Use `--secret-env NAME`
  (Python `secret_env=["NAME"]`) for additional values to redact. AGP masks
  known credentials and common secret variable names. Redaction cannot cover
  arbitrary transformations or the provider's own storage. Treat the stream
  as sensitive. Secrets belong in the environment, never command arguments.
- Foreground execution is operator-only. `--no-agp-tools` is implicit. Native
  skills and named MCP servers work. Use `--strict-mcp` on Claude to exclude
  ambient servers. For authorized bypass in an isolated sandbox, set
  `AGP_ALLOW_BYPASS=1` in the launching environment and request `--permission-mode bypass`.
  For PTYs, delegation, shared budgets or work that outlives the caller, use `agp new`.

## Run AGP over SSH

Put `-H HOST` before the command to run the remote account's `agp`. Use an
SSH alias, hostname, IP address or `user@host`. For example, if you normally
connect with `ssh hetzner`, try this from your laptop.

```sh
ssh -o BatchMode=yes hetzner 'agp --version'
agp -H hetzner overview --json
id=$(agp -H hetzner new echo -p 'first turn')
agp -H hetzner wait "$id" --turn 1
printf '%s\n' 'a second turn' | agp -H hetzner send "$id" - --wait
agp -H hetzner close "$id"
```

`--host` and `--remote` are aliases for `-H`. The system SSH client uses
your SSH config, keys, agent and host verification. `BatchMode=yes` disables
interactive authentication prompts. Verify the host and arrange key access
before unattended use. Install `agp` on the remote non-interactive shell's
`PATH`. The remote CLI starts its usual daemon as needed. AGP opens no
additional listening port for SSH.

Use the remote account's project paths, provider logins and `AGP_HOME`.
For example, `agp -H hetzner new codex -C /srv/project -p 'Review the diff'`
uses the checkout on the VM. Relative paths start in the SSH login directory.
Quote `'~/project'` to let the remote CLI expand it. AGP does no file syncing.

```python
from agport import Client, Session

vm = Client(remote="hetzner")
review = Session.create("codex", client=vm, cwd="/srv/project", prompt="Review the diff")
print(review.wait())
```

The CLI forwards the command, stdin, output and exit status. Use stdin for
long prompts or to keep them out of SSH command lines. Only `attach -i`
requests a terminal. `dashboard` runs on the VM and still needs
[port forwarding](#observe-and-control) for a local browser.

Python needs `agport` 0.4.1 or later on both machines. It sends one JSON request
over SSH per `Client.call`. Remote `Session.spawn()` keeps children on that
host with their normal scope. Initiate SSH from an operator shell. A local
managed worker's `AGP_PARENT` belongs to its own daemon.

Keep the host with each session ID and turn. If SSH disconnects, a dispatched
turn may still be running. Reconnect with `agp -H hetzner show ID --json` or
`wait` before sending again. SSH connection failures normally exit 255 with
diagnostics on stderr. Python raises `PortError`. AGP never retries the send.

## Choose how a session runs

Backend selection is available in `agport` 0.2.0 and later. When upgrading
from 0.1.0, the new daemon migrates the SQLite journal on startup.

```sh
agp providers --check --json
agp new agy -n audit -p "Review the diff for regressions." --wait
agp new claude --backend protocol -n plan -p "Summarize the architecture."
agp new codex --backend exec -n review -p "Review the last commit."
agp new claude --backend pty -n pair -p "Walk me through the test failures."
agp attach pair --interactive
```

| Backend | Codex | Claude Code | Antigravity | Process lifetime |
| --- | --- | --- | --- | --- |
| `exec` | `codex exec --json` | `claude -p` (default) | `agy -p` | One process per turn |
| `protocol` | `codex app-server` (default) | Bidirectional `stream-json` | Bidirectional `stream-json` (default) | Reused across turns |
| `pty` | `codex --remote` on a private Unix socket | Interactive `claude` | `agy --no-server --prompt-interactive` | Reused in a private pseudoterminal |

Agent-port owns the process group, turn numbers, scheduling and journal for
all three modes. The first prompt starts the process. Choose the backend once
with `new` or `adopt`. The built-in `echo` provider runs in-process and accepts
only `exec`. Listing external sessions does not put them under AGP control.

Use `protocol` for a long conversation with structured tool events and
`exec` for occasional jobs. Both use the providers' programmatic interfaces.
For interactive workflows, choose `pty` and use the same `send`, `wait`,
`interrupt` and `close` commands. `show --json` and `ls --managed --json` include the
backend and current provider PID when resident. Treat the session ID as the
stable handle.

For `exec` and `protocol`, AGP discards stray diagnostic lines on provider
stdout before they reach the event stream or journal. Before each JSON object,
AGP allows up to 256 lines and 256 KiB of diagnostics, including blank lines.
The turn fails if either limit is exceeded, a JSON object is malformed or
the provider sends a different JSON type. Send wrapper diagnostics to stderr.

### Steer a running session or queue a follow-up

For a **managed ID or name**, plain `send` starts work if idle. During a
running prompt, it steers when supported and otherwise queues a separate
follow-up. Save `action` and `turn` from `--json`. Two callers steering the
same turn will both receive its final answer.

```sh
agp new codex -n fix -p "Find and fix the intermittent failure." --json
agp send fix "The failure only happens on Python 3.10." --turn 1 --json
agp send fix "Review your final diff for unrelated edits." --queue --turn 1 --json
```

| Managed coding session | Idle | Running with steering | Running without steering |
| --- | --- | --- | --- |
| `send` | Start | Steer | Queue |
| `send --steer` | Error | Steer | Error |
| `send --queue` | Start | Queue | Queue |
| `send --new-turn` | Start | Error | Error |

Use `--new-turn` for independent work that requires an idle worker.
The optional `--turn N` guard on `send`, `--steer` or `--queue` requires
that exact turn to be running. A valid `--effort` override or an active
compaction requires a separate turn. Use `agp providers --json` to check
the `steer` and `queue` capabilities.

**Steering** keeps the current AGP turn number. Wait for turn 1 in the
example. Codex and Claude Code support steering on `protocol`. Codex checks
the active turn ID on `turn/steer`. Claude consumes a second user message
over the running stream and may finish its first response before processing
the correction. AGP waits for the revised answer when it sees the continuation.

All three providers also support steering on `pty`. AGP never types a
correction into a possible approval dialog. Codex uses `turn/steer` on
the terminal's private app server. Claude receives the correction through
a [tool or stop hook](https://code.claude.com/docs/en/hooks). Antigravity
uses its [PostInvocation hook](https://antigravity.google/docs/hooks/?tab=cli)
to add a user message and continue. A running tool or approval prompt can
delay these hooks. Use `agp attach ID -i` for interactive approvals.

For `action="steered"`, `send --json` includes an event `seq` and `delivery`.
For `pending`, check the matching entry in `steers` on the final turn.
`delivered` means the CLI acknowledged the correction or a provider hook
returned it to the CLI. Verify the answer
and any edits yourself. A provider can reject a correction or finish without
confirming it. For `rejected` or `unconfirmed`, inspect `agp logs fix` before
retrying. AGP never resends a correction automatically.

**Queueing** reserves a new turn number. Wait for turn 2 in the example.
All `exec` backends and Antigravity `protocol` queue by default while busy.
Each coding session can reserve up to 32 follow-ups in submission order.
`show` and `overview` report the pending count as `queued`. Each follow-up
starts only after the preceding turn succeeds. Failure, interruption or
daemon restart marks the remaining reservations `interrupted`. Use `--wait`
on `send` to collect the answer directly. A wait timeout leaves the
work in place.

### Automatic permission review

AGP requests **automatic review by default** for Codex, Claude Code and
Antigravity on `exec`, `protocol` and `pty`. This applies to `new`, `adopt`
and the first `send` that adopts a saved conversation. Live messages to
external sessions keep the permissions of the running client.

Use `--permission-mode default` to leave the choice to the provider.
For example, use it to preserve a read-only Codex profile. AGP's `auto`
mode explicitly requests workspace-write, even with a read-only profile.

```sh
agp new codex -n worker -p "Run the tests." --wait --json
agp new codex -n reviewer --permission-mode default -p "Review the diff." --wait --json
agp new claude --permission-mode workspace -p "Fix the typo in README.md." --wait --json
agp show worker --json
agp overview --attention --managed --json
```

Use `--permission-mode` on `new` or `adopt`, or pass `permission_mode`
in Python and standalone MCP. AGP saves the choice across restarts.
Same-provider children inherit the mode. Cross-provider children start
with `auto`. Injected agents cannot change the mode. Older managed
sessions without a saved mode use `auto` for their next turn.

| Provider | `auto` (when omitted) | `workspace` | `bypass` (opt-in) |
| --- | --- | --- | --- |
| [Codex](https://developers.openai.com/codex/cli/reference/) | Workspace-write with [automatic review](https://learn.chatgpt.com/docs/sandboxing/auto-review) of on-request approvals | Workspace-write with approvals set to `never` | Danger-full-access with approvals set to `never` |
| [Claude Code](https://code.claude.com/docs/en/permission-modes) | `auto`, subject to model, account and settings | `acceptEdits` | `--dangerously-skip-permissions` |
| [Antigravity](https://antigravity.google/docs/cli/modes/) | `auto`, which can fall back to default if the terminal sandbox is unavailable | `accept-edits` | `--dangerously-skip-permissions` |

`workspace` has provider-specific limits. Codex runs commands in its
sandbox without asking for escalation. Claude and Antigravity can accept
edits while still denying other tools. Use OS isolation for untrusted code.

`permission_mode` records the request. For `auto`, `workspace` or `bypass`, check
`effective_permission_mode` in `wait --json`, `show --json` or `overview --json`.
An exact match confirms the policy. `unknown` means AGP lacks
confirmation, for example when a transcript is missing or Antigravity
only reports its tool permission preset. A confirmed change includes
`permission_fallback` and appears in `overview --attention`. A turn can still
complete successfully. Plain `wait` prints warnings to stderr.

Automatic review can still deny actions. AGP never retries the prompt or
switches to bypass when auto is unavailable. `agp providers --json` lists
accepted `permission_modes` and `default_permission_mode` per backend.
Check the actual turn to verify support in the installed CLI. With
`--permission-mode default` AGP sends no mode override. The provider may
still select auto if configured to do so. Separate tool grants still apply.

#### Unattended sessions on an isolated host

**Bypass can allow arbitrary commands with the daemon user's access.**
Use a disposable, isolated environment without sensitive files or credentials.
Start a fresh daemon there and request bypass for a specific session.

```sh
AGP_ALLOW_BYPASS=1 agp start
agp new codex --permission-mode bypass --max-children 0 -p "Run the tests." --wait --json
```

The startup flag alone leaves the default at `auto`. An existing daemon keeps
its startup environment. To change it, let active turns finish, run `agp stop`
and start again with or without the flag. AGP checks the grant before creating
or adopting a bypass session and again before running saved work. A child
can inherit bypass only from a bypass parent using the same provider.

Codex protocol checks the sandbox and approval policy before sending the
prompt in `workspace` and `bypass`.

With `--backend pty --permission-mode bypass`, AGP also passes two
provider-specific settings for the lifetime of the worker.

- Claude Code skips the [bypass confirmation](https://code.claude.com/docs/en/settings-reference#skipdangerousmodepermissionprompt).
  It can still ask you to trust a new repository.
- Antigravity receives the session's working directory in
  [`trustedWorkspaces`](https://antigravity.google/docs/cli/reference/).
  This authorizes project code to run. AGP leaves extra directories out of
  that list. Complete first-run setup once with `agy` under the daemon's account.

AGP leaves your saved settings unchanged. Use `agp attach ID -i` if the
provider is waiting for sign-in, onboarding or a separate trust decision.

On some hosts, Codex can return an answer even if Bubblewrap, user namespaces,
Landlock or seccomp prevented the shell from starting. AGP fails the turn
when it recognizes a startup error in a failed command, provider error or
recent transcript. Check the host settings and any partial work. On an
already isolated machine, you can explicitly create a separate bypass session.
AGP never changes the policy or resubmits the prompt on its own.

### Antigravity CLI

Install [Antigravity CLI](https://antigravity.google/docs/install/), run
`agy login` and check `agp providers --check`. The adapter uses the
[headless interface](https://antigravity.google/docs/cli/headless/) and
`--no-server` from the 1.6 series. Tested with `agy 1.6.4`.

```sh
agp new agy -n reviewer --effort high --instructions "Review only." -p "Find a risky change."
agp wait reviewer --json
agp send reviewer "Suggest a test for it." --effort low --wait
agp context reviewer
agp close reviewer
```

The default `protocol` backend sends prompts over stdin. `exec` passes the
prompt to `-p`, so it appears in process listings and must be under 128 KiB.
AGP disables slash command expansion on these two headless backends unless
you assign native session skills. On restart or effort
changes, AGP resumes the recorded `conversation_id` with `--conversation`.
An interrupt stops the worker. Use `send` to continue the same conversation.

Use `pty` to join a running Antigravity turn or respond to a workspace
trust or tool approval prompt. After first-run setup, [opt-in bypass](#unattended-sessions-on-an-isolated-host)
can start a PTY in a new working directory without attaching.

```sh
agp new agy --backend pty -n pair-agy -p "Review the changes in this repo."
agp attach pair-agy -i    # during the turn, Ctrl-] to detach
agp wait pair-agy --json
agp send pair-agy "Which test should I run first?" --wait
```

In `agy` 1.6.4, the initial interactive prompt can run before MCP tools
finish loading. Use a follow-up turn for delegation or the compatibility reader, or choose `protocol`
when the first prompt needs MCP. Set PTY effort at creation.

On `exec` and `protocol`, the `usage` object on `wait --json` reports per-turn token counts. AGP subtracts
previous cumulative counters across process restarts. On first adoption or
after an interruption, only observed model calls may be available. The context
estimate uses the last model call and leaves the window size unknown.
Antigravity's saved-conversation maintenance command operates on storage.
Manual context compaction remains unavailable for `agy`.

The following operator options apply to `agy`. Antigravity children inherit
these permissions and the raw `--mcp-config` file. [Named MCP servers](#assign-mcp-servers)
require an explicit grant to each child.

| CLI | Python and standalone MCP | Effect |
| --- | --- | --- |
| `--permission-mode plan` | `permission_mode="plan"` | In addition to `auto` and `default`, choose `plan`, `workspace` (alias for `accept-edits`), `accept-edits` or `bypass`. |
| `--sandbox` | `sandbox=True` | Request the Antigravity terminal sandbox. |
| `--allow-tool RULE`, `--deny-tool RULE` | `allowed_tools`, `disallowed_tools` | Repeatable permission rules, passed as arrays in Python and MCP. |
| `--tool-permission strict` | `tool_permission="strict"` | Choose `request-review`, `strict`, `proceed-in-sandbox` or `always-proceed`. |
| `--mcp-config PATH` | `mcp_config` | Private JSON file with an `mcpServers` object. Reserve `agp` for the injected server. Use a trusted file owned by you with mode 0600. |

AGP requires the daemon startup opt-in `AGP_ALLOW_BYPASS=1` for `bypass` or
`always-proceed`. These settings can allow arbitrary commands without review.
A headless permission denial records a `denied` event and fails the turn even
when the CLI exits successfully. Check `agp logs ID` before retrying.

AGP passes permission and model provider settings through
[`--settings`](https://antigravity.google/docs/cli/reference/). The CLI rejects
`mcpServers` there. Each worker gets a private temporary directory via
`--add-dir` containing [MCP configuration](https://antigravity.google/docs/mcp/)
and standing instructions under `.agents/`. AGP preapproves the scoped
`mcp(agp/*)` tools and removes that directory when the worker exits. The
project and user configuration files stay untouched.

### Set a worker's defaults and limits

```sh
agp new codex -n reviewer --effort high --max-runtime 600 --max-children 0 \
  --instructions 'Review only. Cite file paths and line numbers.' \
  -p 'Check the last commit for compatibility regressions.'
agp wait reviewer --turn 1
agp send reviewer 'Summarize the biggest risk.' --effort low --wait
agp show reviewer --json
```

Set these options on `new`. AGP stores them with the managed session and
reapplies them on resume. The next ordinary turn in this example uses `high`.

| Option | Effect |
| --- | --- |
| `--effort LEVEL` | Choose default reasoning effort. Override one managed `exec` or `protocol` turn with `send --effort`. The available levels depend on the model. |
| `--permission-mode workspace` | Set `auto`, `default`, `workspace` or opt-in `bypass` on `new` or `adopt`. Omit for [automatic permission review](#automatic-permission-review). |
| `--instructions TEXT` | Append standing guidance to Codex developer instructions, Claude's system prompt or Antigravity workspace rules. The user's prompt stays separate. |
| `--skill DIR` | Assign a [session skill](#assign-skills-to-one-session) by directory or `SKILL.md` path. Repeat for more skills. |
| `--skill-mode native` | Use provider discovery (default). Choose `mcp` for AGP's text reader. |
| `--mcp NAME` | Assign a [registered MCP server](#assign-mcp-servers) on `new` or `adopt`. Repeat to select more. |
| `--output-schema FILE` | Require each `exec` or `protocol` answer to match a JSON object schema. AGP reads the file once and stores its contents. |
| `--max-runtime SECONDS` | Interrupt each turn at its wall-clock limit, including provider startup. A waiter's `--timeout` only stops waiting. |
| `--max-children N` | Cap open direct AGP children. Use 0 to disable AGP delegation. Close finished children to free slots. |
| `--no-agp-tools` | Omit the injected MCP server and delegation instructions. Sets the child limit to zero and requires native mode for any assigned skills. |
| `--add-dir DIR` | Request another workspace directory from the provider. Repeat for more directories. Relative paths resolve from the caller's directory. |

Codex, Claude and Antigravity support these options on `exec` and `protocol`. PTY
accepts effort at launch and has no schema support. Echo supports only
the two limits. Children inherit both limits and may tighten them. Each
child must explicitly request any extra directories from its parent's
grants. A time limit applies independently to each turn. Interrupting a
parent leaves running children alone. Provider permissions still apply.
Claude PTY can pause for a trust decision on a new `--add-dir` path.
Use `agp attach ID -i` to inspect and answer the prompt.

For machine-readable results, save an object schema like the following
in `review.json` and pass `--output-schema review.json` to `new`.

```json
{"type":"object","properties":{"risk":{"type":"string"}},"required":["risk"],"additionalProperties":false}
```

`agp wait ID --json` returns the validated object in `output` alongside
the original `answer` string. Invalid output fails the turn. Use a schema
up to 64 KiB with only local references. Providers may support a subset
of JSON Schema. Keep secrets out of settings, which appear in the journal
and may appear in process arguments.

Claude protocol resumes the same conversation in a fresh process when
effort changes. Codex protocol can also resume to restore automatic
effort after a one-turn override. With custom instructions, Codex `exec` and `pty` use a
short-lived local app server to read existing developer instructions
before launching the provider.

On `new` and `run`, select Claude built-ins separately from the tools you
preapprove. For example, expose Read and Bash and preapprove only Read.

```sh
agp run claude --builtin-tools Read,Bash --approve-tool Read -p 'Inspect the project'
```

| CLI | Python and operator MCP | Effect |
| --- | --- | --- |
| `--builtin-tools Read,Bash` | `builtin_tools=["Read", "Bash"]` | Select Claude built-ins. An empty string or empty list disables them. |
| `--approve-tool Read` | `approved_tools=["Read"]` | Request preapproval for a Claude built-in or an Antigravity rule. Repeat as needed. |
| `--deny-tool Edit` | `disallowed_tools=["Edit"]` | Exclude a Claude built-in or add an Antigravity deny rule. |

With an explicit selection, every Claude approval must be in that selection.
Other tools remain subject to the provider's permission mode and settings.
MCP servers have separate controls. Tools such as Bash can still run arbitrary
commands. Same-provider children inherit tool restrictions.

Existing `--tools` (Claude), `--allow-tool` and `allowed_tools` keep their
behavior. They select and preapprove built-ins on Claude. Antigravity
`--allow-tool` adds an approval rule and leaves the tool catalog intact.
Use these options separately from `--builtin-tools` and `--approve-tool`.
Codex rejects these built-in tool controls.

Check `agp providers --json` for `session_options`, `allowed_tools_effect`
and `workspace_policy`. The latter describes what AGP requests for
`--permission-mode workspace`. Codex requests a workspace-write sandbox.
Claude and Antigravity request automatic edit acceptance. Check
`effective_permission_mode` and `permission_fallback` on each turn.

### Limit token use and cost

Set budgets on `agp new`. Each turn gets its own limit. A session limit is a
shared pool for that session and all its descendants, including closed children.
For example, give a Claude worker up to $1 per turn and $3 across its tree, or
set token limits for a Codex worker.

```sh
agp new claude -n review --max-cost-usd 1 --max-session-cost-usd 3 \
  -p "Review the latest changes and report regressions."
agp new codex -n repair --max-tokens 80000 --max-session-tokens 200000 \
  -p "Find the cause of the failing test."
agp show review --json
agp wait review --turn 1 --json
```

| Per turn | Shared across the session tree | Supported providers |
| --- | --- | --- |
| `--max-tokens N` | `--max-session-tokens N` | Codex, Claude Code and Antigravity on `exec` or `protocol` |
| `--max-cost-usd USD` | `--max-session-cost-usd USD` | Claude Code on `exec` or `protocol` |

`--max-budget-usd` and `--max-session-budget-usd` are aliases for the USD flags.
Use `max_tokens`, `max_session_tokens`, `max_cost_usd` and `max_session_cost_usd`
with Python `Session.create`, `spawn` or MCP `new`. Omit a limit to leave it unset.
Children inherit limits and can tighten them. AGP rejects a backend that cannot
honor a requested or inherited limit, including PTY and echo. Use tokens for
trees that mix providers. Steering keeps the current turn's budget. A queued
turn gets a fresh turn limit and must still fit the shared pool at dispatch.

**Usage can exceed the limit.** AGP checks reported usage as it arrives.
A model request can finish before the first usage update. Concurrent workers
can all have requests in flight. Work already performed stays on disk.
Check `budget_enforcement` under each backend in `agp providers --json`.

| Backend | When AGP can stop work |
| --- | --- |
| Codex protocol | On token usage updates (`model`). |
| Codex exec | At turn completion (`turn_end`). A breach fails the turn and stops queued work. |
| Claude exec and protocol | On preliminary assistant counts and final results (`model_estimate`). For USD, AGP also passes the smaller of the remaining shared allowance and the turn limit to Claude's `--max-budget-usd` (`native`). A USD cap starts a fresh CLI process for each turn and resumes the conversation. |
| Antigravity exec and protocol | On completed model steps and final results (`model`). |

AGP counts provider total tokens when available. Otherwise it adds input and
output, including Claude's separately reported cache reads and writes. These
are usage counters across requests. `agp context` measures window occupancy.
USD uses Claude's reported model cost, which may differ from subscription charges.

Read `budget.tokens` or `budget.cost_usd` on `agp show ID --json` for cumulative
`used`, `limit` and effective `remaining`. Shared totals persist across daemon
restarts independently of event detail settings. `agp wait ID --json` returns
the turn's `usage`. Exceeding a limit fails the turn with `budget_exceeded`.
Exceeding a shared limit also stops running turns in the affected subtree.
An exhausted pool rejects further work. Missing counters can produce
`budget_unavailable` and a null remaining balance. Check for partial work
before deciding whether to start a new session.

### Assign skills to one session

Give a worker a set of [Agent Skills](https://agentskills.io/specification)
without installing anything in the project or your home directory.

```sh
id=$(agp new codex --skill ./skills/review --skill ./skills/testing/SKILL.md \
  -p 'Use the review skill to check the latest commit. Suggest a regression test.')
agp show "$id" --json
agp wait "$id"
```

Use `--skill` with `new`, `adopt` or `run` on Codex, Claude Code and Antigravity.
Paths resolve from the invoking directory even with `-C` or `--worktree`.
To try the bundled guide, use `agp new claude --skill "$(agp prime --path)"`.

A plain Markdown file at `skills/review/SKILL.md` is enough.

```markdown
# Review

Review changes for regressions and missing tests.

Start with the staged diff. Report the file and line for each finding.
```

AGP infers `review` from the directory and uses the first paragraph as the
description. It looks in the first 16 KiB, folds whitespace and takes up to
1,024 characters. A heading alone can supply the description. **The description
is visible in the skill catalog**, so keep private details out of it.
Use distinct directory names. AGP replaces spaces and unsupported characters
with hyphens and limits names to 64 characters. To override either field,
provide both `name` and `description` in YAML front matter. An opening `---`
requires a valid header.

New assignments use **native discovery**. AGP records the names, descriptions,
absolute paths and `skill_mode` in `agp show ID --json`. It provisions the
selected skills each time a worker starts, including resumes. The provider
decides when to load instructions. Its existing skills remain available.
This works with `--max-children 0`.

| Provider | How AGP supplies skills | Explicit request for a skill named `review` |
| --- | --- | --- |
| Codex | [Process-local skill roots](https://learn.chatgpt.com/docs/app-server) on the worker's own app server | `agp new codex --skill ./skills/review -p '$review Check the diff'` |
| Claude Code | [Session plugin](https://code.claude.com/docs/en/cli-reference) loaded with `--plugin-dir` | `agp new claude --skill ./skills/review -p '/agp:review Check the diff'` |
| Antigravity | [Workspace skills](https://antigravity.google/docs/skills/) under `.agents/skills` in AGP's private workspace | `agp new agy --skill ./skills/review -p '/review Check the diff'` |

**Assign trusted, dedicated directories without secrets.** Native skills can
include scripts, hooks and provider-specific permissions. In Antigravity,
leading slash commands can expand on headless turns with native skills.
Provider policy, naming conflicts and skill metadata can affect availability.
Keep the source directories in place. For plain Markdown, AGP adds the
generated header to a private native copy and leaves the source untouched.
Codex reads skills with existing headers directly. Claude and Antigravity
always get fresh private copies. Copies are removed on worker exit.
Copies preserve executable scripts, omit dotfiles and `__pycache__` and reject
links and special files. Staging is bounded to 64 MiB and 4,096 entries per worker.

Codex `protocol` registers roots before starting or resuming a thread.
With native skills, `exec` and `pty` use a private Unix socket for the CLI's
connection to the worker's server. Codex `exec` uses a one-turn stdio app
server for output schemas and for saving or restoring implicit effort after
an override. The worker still exits after each turn.

For older CLIs or a text-only reader, choose `--skill-mode mcp` on `new` or
`adopt` (`skill_mode="mcp"` in Python and operator MCP). AGP supplies the
catalog and `read_skill(name="review", path="references/checklist.md")`.
Omit `path` for the original `SKILL.md`. The tool reads current UTF-8 files up to 256 KiB
inside the skill directory, rejects symlinks and never executes scripts.
Earlier sessions keep this mode. AGP never retries a prompt in a different mode.

```python
from agport import Session

lead = Session.create("codex", skills=["./skills/review", "./skills/testing"])
child = lead.spawn("agy", skills=["testing"], prompt="Check test coverage.")
```

Children start with no AGP skills. When you pass skills they use the parent's
mode. Use the assigned names (`review` even for `/agp:review`) from the parent's
catalog using `spawn`, injected MCP `new(provider="agy", skills=["testing"])`
or `agp new agy --skill testing` inside the parent. Operator MCP `new` and
`adopt` take paths just like the CLI. For a permanent link to AGP's own
operating guide, see [`agp skill install`](#give-an-agent-the-operating-guide).

### Assign MCP servers

`postgres` in `--mcp postgres` is an alias you define for this port. Register a
trusted executable or a Streamable HTTP endpoint once, then select it on
Codex, Claude Code or Antigravity sessions. For example, given an installed
server at `/opt/tools/postgres-mcp` that reads `DATABASE_URI`, and a remote
server that accepts bearer tokens, run the following with your own paths and URL.

```sh
agp mcp add postgres --env DATABASE_URI=POSTGRES_URI -- /opt/tools/postgres-mcp
agp mcp add docs --url https://docs.example.org/mcp --bearer-token-env DOCS_TOKEN
agp mcp ls --json
agp new codex --mcp postgres --mcp docs -n analyst
agp new claude --mcp docs
agp adopt agy:ID --mcp postgres
```

`add` and `ls` work offline. AGP saves definitions in the private
`$AGP_HOME/config.toml` (default `~/.agent-port/config.toml`, mode 0600).
It performs no package lookup or download. The provider launches the stdio
command when it connects. Put all server arguments after `--`. A launcher
such as `uvx` or `npx` may fetch code at that point. Use a trusted, pinned
version and a least-privilege account such as a read-only database role.

You can also edit the same file directly alongside `[providers...]` tables.

```toml
[mcp.postgres]
command = "/opt/tools/postgres-mcp"
args = []
env = { DATABASE_URI = "${POSTGRES_URI}" }

[mcp.docs]
url = "https://docs.example.org/mcp"
bearer_token_env = "DOCS_TOKEN"
```

- `--env KEY` forwards that variable. `--env KEY=SOURCE_VAR` renames it.
  Supply variable names only. Export their values **before the daemon
  starts**. Keep secrets out of commands, arguments and URLs. Use HTTPS
  beyond loopback. URLs cannot contain credentials, query strings or fragments.
- **Unattended calls need permission.** Provider defaults can block a call
  that requires confirmation. If you trust every tool on a server, register
  it with `agp mcp add docs --approve-tools --url https://docs.example.org/mcp`
  or set `approve_tools = true` in its table. This grants approval to every
  session assigned that alias. Provider restrictions still apply.
- `agp show ID --json` records the selected names in `mcp`. AGP reloads
  definitions before each turn and replaces a resident worker if the
  selection's configuration changed. `agp mcp remove NAME` unregisters an
  alias. It leaves current turns alone. Future turns that need the alias
  fail until restored. Reusing the name changes what existing sessions get.
- Choose unique names, avoiding `agp`, `__` and names already configured
  in your providers. AGP adds servers through [Codex](https://developers.openai.com/codex/mcp/),
  [Claude Code](https://code.claude.com/docs/en/mcp) and
  [Antigravity](https://antigravity.google/docs/mcp/) session configuration.
  Providers may also load their own servers. AGP rejects duplicate names
  across `--mcp` and Antigravity's `--mcp-config`. Use `protocol` if its first
  turn needs MCP.
- Resolved values can appear in private temporary worker files, MCP server
  environments and native tool output. Codex bearer tokens use its
  `http_headers_helper` option (tested on 0.180.0) to keep them out of
  shell snapshots. AGP removes its temporary files on
  worker cleanup and redacts exact secret values in journaled provider
  messages and errors. Use a trusted OS account and workspace.

```python
from agport import Session

lead = Session.create("codex", mcp=["postgres", "docs"])
child = lead.spawn("claude", mcp=["docs"], prompt="Look up the migration guide.")
```

Children get no named servers by default. Grant a subset with `spawn`,
injected MCP `new(provider="agy", mcp=["docs"])` or `agp new agy --mcp docs`
inside the parent. Standalone `agp mcp` still serves AGP tools over stdio.
Its operator can call `list_mcp()` and pass `mcp` to `new` or, with
`--native`, `adopt`. Only the operator CLI can edit the registry.

#### Choose which servers and tools a worker can use

Suppose a remote database server exposes `query`, `describe` and `execute`.
Register it with access to the first two, preapprove only `query`, then
give one worker access to `query` alone.

```sh
agp mcp add db --url https://db.example.org/mcp \
  --header-env X-API-Key=DB_API_KEY --header-env X-Tenant=DB_TENANT \
  --allow-tool query --allow-tool describe --approve-tool query
agp new claude --strict-mcp --mcp db --allow-mcp-tool db.query -n analyst
agp new codex --mcp db --deny-mcp-tool db.describe
```

`--strict-mcp` is **opt-in** on `new` and `adopt`. By default a provider can
also load its own configured servers. On Claude Code, AGP passes
[`--strict-mcp-config`](https://code.claude.com/docs/en/cli-reference)
to skip user, project and plugin MCP configuration. AGP's own server stays
available. Provider built-ins and managed policies still apply. Codex and
Antigravity reject strict mode because AGP cannot guarantee exclusion of
other servers. A strict parent requires strict children. For example, a
strict Claude session cannot delegate to Codex. Check `session_options`
in `agp providers --json` for each backend.

| Scope | Options | Effect |
| --- | --- | --- |
| `agp mcp add` | `--header-env NAME=VAR` | Resolve an HTTP header from the daemon environment. Repeat for more headers. Use a variable name, never a secret value. |
| `agp mcp add` | `--allow-tool NAME`, `--deny-tool NAME` | Limit the alias to listed tools, or block specific names across all assignments. |
| `agp mcp add` | `--approve-tool NAME` | Request unattended calls to the specified tool. Other tools keep provider defaults. Use `--approve-tools` for all available tools. |
| `agp new` or `agp adopt` | `--allow-mcp-tool SERVER.TOOL`, `--deny-mcp-tool SERVER.TOOL` | Narrow access on an assigned alias. Repeat for more tools. Other aliases are unchanged. |

Use exact tool names. An allowlist excludes future tools until added. Access
and approval are separate. A denied tool stays blocked even with blanket
approval. Children that receive an alias inherit the parent's filters and
can only narrow them. Python and MCP use `strict_mcp=True`,
`allowed_mcp_tools=["db.query"]` and `denied_mcp_tools=["db.execute"]`.
The equivalent registry entry in `config.toml` is

```toml
[mcp.db]
url = "https://db.example.org/mcp"
header_env = { X-API-Key = "DB_API_KEY", X-Tenant = "DB_TENANT" }
allowed_tools = ["query", "describe"]
approve_tools = ["query"]
```

Use `denied_tools = ["execute"]` for a denylist. A custom `Authorization`
header supplies the full header value and conflicts with `bearer_token_env`.
Register header references before starting the daemon or restart it after
exporting new variables. AGP resolves values for the assigned worker only.

On all three providers, AGP routes filtered aliases through a local process
using the Python MCP SDK. It filters each `tools/list` page and checks every
`tools/call` before forwarding it over stdio or Streamable HTTP. Codex waits
for filtered servers to start. For filtered HTTP servers, configure credentials
explicitly since the relay cannot use a provider's saved MCP login. Unfiltered
aliases use provider-native connections.

These controls apply to tools on the assigned alias. They leave prompts,
resources, shell access and other connections to the same service unchanged.
Use scoped credentials and separate accounts for untrusted workloads.

### API gateways and keys

Apply a gateway to one managed Claude, Codex or Antigravity session.
`MY_KEY` below is the **name** of a variable available when the daemon started.
Keep credentials out of URLs, prompts, command arguments and session settings.

```sh
agp new claude --base-url https://gateway.example/anthropic --api-key-env MY_KEY -p "Review the diff"
agp new codex --base-url https://gateway.example/v1 --api-key-file ~/.config/keys/codex --backend exec
```

Choose one key reference. Omit the URL to use the provider's standard API.
Custom URLs require an explicit reference and accept HTTP(S) without user
info, query strings or fragments. Use HTTPS beyond loopback. URLs are routing
information and can appear in the journal and Codex process arguments.
`agp show` displays only the host for a direct URL.

For reusable profiles create `$AGP_HOME/config.toml` (default
`~/.agent-port/config.toml`). The config and each key file must be regular
files owned by you and private to your account (`chmod 600`). Use absolute
paths in TOML. Each key file contains just the key, with an optional newline.

```toml
[providers.claude]
default_endpoint = "team"

[providers.claude.endpoints.team]
base_url = "https://gateway.example/anthropic"
api_key_env = "MY_KEY"
# auth_token = true                 # use a bearer token
# model = "your-gateway-model"
# header_env = { X-Tenant = "TENANT_HEADER" }

[providers.codex]
default_endpoint = "reviews"

[providers.codex.endpoints.reviews]
base_url = "https://gateway.example/v1"
api_key_file = "/home/me/.config/keys/codex"
```

Use `--endpoint NAME` to select a profile instead of the default. Direct key
references replace the entire default profile. Without a selection or default,
AGP uses the provider's native API key and base URL environment variables
when set, otherwise the CLI login. A missing named profile or missing key
fails the turn. Fix the configuration before sending another prompt.

- Claude receives `ANTHROPIC_API_KEY` (or `ANTHROPIC_AUTH_TOKEN` with
  `auth_token = true`), `ANTHROPIC_BASE_URL` and optional `ANTHROPIC_MODEL`.
  [Claude environment variables](https://code.claude.com/docs/en/env-vars)
- Codex receives `OPENAI_API_KEY` and uses a per-process
  [model provider](https://developers.openai.com/codex/config-reference/)
  with `wire_api = "responses"`. Specify the API root including any `/v1`
  prefix. The gateway must support the Responses API.
- For Antigravity, use `[providers.agy.endpoints.team]` with `api_key_env`
  or `api_key_file`. AGP sets `GEMINI_API_KEY` and `modelProvider = "gemini"`.
  An optional `base_url` sets `GOOGLE_GEMINI_BASE_URL`. For Application Default
  Credentials, use `adc = true` in place of a key reference, optionally with
  `quota_project` and `location`. The daemon also recognizes `AGY_ADC_AUTH=true`.
- On Claude and Codex, optional `header_env` maps extra header names to daemon
  environment variable names. AGP supplies the values through the provider process
  environment. Native provider config files stay untouched.

AGP rereads profiles and key files before each turn and readiness check.
Replace files atomically with private copies. Active turns finish with their
original credentials. A changed endpoint or key causes an idle protocol or PTY
worker to resume the same native conversation in a fresh process on the next
turn. An environment reference always reads the daemon's startup environment.

Same-provider children inherit the selection. Grant alternatives with
`--allow-endpoint NAME` or `--allow-endpoint PROVIDER:NAME` (repeatable).
A child must explicitly request a granted profile to use a different
provider's configured default. A child can pass on a subset of its grants.
Only operators can set direct URLs and key references.

```sh
agp new claude --endpoint team --allow-endpoint codex:reviews
```

```python
from agport import Session

lead = Session.create("claude", endpoint="team", allow_endpoints=["codex:reviews"])
review = lead.spawn("codex", endpoint="reviews", prompt="Review the diff")
print(review.wait())
```

Python `Client.create` and MCP `new` use `endpoint`, `allow_endpoints`, `base_url`,
`api_key_env` and `api_key_file`. AGP stores references and redacts resolved
keys and header values in provider messages and errors before journaling.
Provider processes, their tools and same-account processes can still read
their environment. Use trusted workspaces and keep unrelated secrets out
of the daemon environment.

### Check provider readiness

`agp providers` lists installed CLIs, default backends and capabilities without
launching any CLI. Add `--check` to see CLI versions, sign-in state and local
readiness. Use `agp providers --check --json`, Python `Client().providers(check=True)`
or MCP `providers(check=true)` before choosing a worker.

Each entry in `backends` lists `session_options`, `effort_levels` and
`turn_effort`. These describe AGP's adapter support. The selected CLI
version and model determine which levels actually work.

The daemon checks the default route for each provider. It runs `--version`
and, for login or ADC setups, `codex login status`, `claude auth status --json`
or `agy login --status`.
Commands run in parallel with a five-second timeout. The checks send no prompts.

- `auth_mode` is `login`, `api_key`, `adc` or `unknown`. `endpoint` is the configured
  host without port or path, or null when no host is configured.
- `ready` requires a recognizable CLI version plus confirmed login or locally
  available API credentials. Echo is always ready.
- `authenticated` is true for confirmed login, false for explicit sign-out
  and null for unverified API keys, unknown or inapplicable status.
- `reason` is null when ready, otherwise `missing_cli`, `missing_api_key`
  (including missing header references), `invalid_endpoint`, `signed_out`,
  `auth_unknown`, `version_unknown` or `timeout`.

A successful report exits 0 even if a provider is unavailable. Check each
provider's `ready` flag. Model access, quota, network connectivity and backend
compatibility are untested. After signing in through the provider CLI, rerun
the check to get current results.

### Join an interactive turn

Run `agp attach ID -i` from a local terminal during a PTY turn to see the
provider UI and respond to prompts. **Ctrl-] detaches. Ctrl-C interrupts
the managed turn.** Attachment ends when the turn finishes. Use `agp send`
for the next turn. Only one operator can control a terminal at a time.
Ordinary `agp attach ID` follows the journal across turns in every backend.

PTY completion uses provider callbacks.

- [Codex notifications](https://developers.openai.com/codex/config-advanced/#notifications)
  replace the process-local `notify` command for this session.
- [Claude Code hooks](https://code.claude.com/docs/en/hooks#stop) report
  `Stop` and `StopFailure` through `--settings`.
- [Antigravity hooks](https://antigravity.google/docs/hooks/?tab=cli) run
  from the worker's temporary `.agents/hooks.json`. `PreInvocation` records
  the conversation ID and the starting step. On `Stop`, AGP reads the current
  turn's final model reply from the local transcript. Use Ctrl-C to interrupt
  reliably. Escape can also dismiss dialogs, so AGP checks that the conversation
  has gone idle before treating Escape as cancellation.

An approval dialog or a missing callback can leave a turn waiting. Use a
bounded wait, attach to inspect, then interrupt if needed. Interrupting before
the provider reports its native ID can leave no context to resume.

Raw terminal bytes stay in a bounded in-memory buffer. The journal captures
prompts and reported answers, with less detail about intermediate tools than
the structured modes. The initial PTY prompt is a command-line argument and
may be visible in process listings. Keep secrets out of prompts. PTY prompts
must be under 128 KiB and free of terminal control codes. Use `protocol` for
larger inputs.

## Give an agent the operating guide

The Python package includes an `agent-port` skill. Run `agp skill install`
to link it for each provider CLI on your `PATH`. To set up just one provider
or prepare a machine before its CLI is installed, name it explicitly.

```sh
agp skill install              # detect codex, claude and agy on PATH
agp skill install codex        # only Codex
agp skill install claude       # only Claude Code
agp skill install agy          # only Antigravity
agp skill status --json        # check all user-level locations
agp skill uninstall claude     # remove the matching Claude link
agp skill uninstall            # remove matching links for all providers
```

| Provider | User-level link |
| --- | --- |
| [Codex](https://learn.chatgpt.com/docs/build-skills) | `~/.agents/skills/agent-port` |
| [Claude Code](https://code.claude.com/docs/en/skills) | `~/.claude/skills/agent-port` or `$CLAUDE_CONFIG_DIR/skills/agent-port` |
| [Antigravity](https://antigravity.google/docs/skills/) | `~/.gemini/config/skills/agent-port` |

These commands run offline. The links point to the directory printed by
`agp prime --path`, so package updates at the same path update the skill.
Repeated installs are safe. Before deleting or switching environments,
run `agp skill uninstall` from the old environment. AGP only removes links
that resolve to its current bundle, including equivalent hand-made links.
It preserves other links, broken links, files and directories. Check
`agp skill status` to resolve a conflict. Project-level skills are separate.

Tell a new supervisor to **run `agp prime` before using agent-port**. It prints
a compact guide you can also include in a startup prompt. An MCP-only agent
can call `prime()`. Both read the [bundled skill](https://github.com/nasimrahaman/agent-port/blob/main/src/agport/skills/agent-port/SKILL.md)
locally without starting the daemon, reading sessions or invoking a provider.

```sh
agp prime
agp prime orchestration-patterns
agp prime --json                  # text, current topic and available topics
agp prime --path                  # absolute directory containing SKILL.md
```

Ask for more detail with `agp prime TOPIC` or MCP `prime(topic="TOPIC")`.

| Topic | What it covers |
| --- | --- |
| [commands](https://github.com/nasimrahaman/agent-port/blob/main/src/agport/skills/agent-port/references/commands.md) | CLI and MCP equivalents, runnable offline examples and Python |
| [session-lifecycle](https://github.com/nasimrahaman/agent-port/blob/main/src/agport/skills/agent-port/references/session-lifecycle.md) | When to reuse, adopt, observe or close a session |
| [orchestration-patterns](https://github.com/nasimrahaman/agent-port/blob/main/src/agport/skills/agent-port/references/orchestration-patterns.md) | Parallel worktrees, bounded delegation and independent verification |
| [output-schemas](https://github.com/nasimrahaman/agent-port/blob/main/src/agport/skills/agent-port/references/output-schemas.md) | JSON records, pagination and exit codes |
| [troubleshooting](https://github.com/nasimrahaman/agent-port/blob/main/src/agport/skills/agent-port/references/troubleshooting.md) | Timeouts, interrupted work, limits and recovery |

This checkout links the same skill under `.agents/skills/agent-port` and
`.claude/skills/agent-port`. To use it in another project, copy the directory
printed by `agp prime --path` into that project's skills directory as
`agent-port`. The CLI and MCP guide work without installing a skill.

## Check progress across sessions

Start a supervisor pass with `agp overview --json`, Python `Client().overview()`
or the MCP `overview` tool. One call returns counts and a page of short
prompt, progress and activity previews. Sessions needing attention come
first, followed by running turns, then other sessions ordered by recency.

```sh
agp overview --json
agp overview --attention --managed --json
agp overview --provider claude --cwd ~/python --max-bytes 4096 --json
```

Check `attention` for blockers, input requests, failures, interruptions,
permission denials and permission mode fallbacks. A denial may have been worked around. Each row
keeps its underlying `status` alongside the summary `state` and its `basis`.
For example, a worker can finish a turn asking for credentials. If it reports
that blocker, the supervisor sees `status=completed` and `state=blocked`.
Use `agp wait ID --turn N --json` to collect the actual result.

From inside a running managed agent, report progress through the injected
MCP tool `report(state="blocked", summary="Need a test account")`, Python
`Client().report(...)` or the CLI.

```sh
agp report needs-input "Which database should the migration target?"
agp report working "Using staging. Running the migration tests."
agp report done "Migration applied on staging. All 24 tests passed."
```

Each update belongs to the caller's current turn and leaves it running. The
latest report replaces the previous one in the overview. A new turn starts
fresh. A successful turn with a `done` report shows `done`. A successful
turn without a report shows `completed`. Verify results independently.

The operator CLI and Python include open external sessions. Use `--managed`
to omit them and `--all` to include archived managed sessions. MCP needs
`agp mcp --native` to see external sessions. Managed agents see only their
descendants. Claude activity comes from its registration. Codex activity
uses recorded turn events in the last 256 KiB of the transcript. `open`
alone leaves activity unknown. AGP reads locally without asking a model to
interpret conversations. Previews may contain sensitive text.

By default the JSON page fits 8,192 UTF-8 bytes and 20 sessions. Set
`--max-bytes` (1,024–65,536) and `--limit` (1–100) to change those bounds.
If `next_offset` is non-null, pass it as `--offset` with the same filters.
Counts cover every matching session. Ordering can change between live reads.

## Inspect tool calls and usage

Use the full journal to see what a managed worker ran and which call failed.
For example, follow the worker in one terminal or read a page in a script.

```bash
agp attach tests --json --detail full
agp logs tests --after 0 --limit 50 --json --detail full
agp wait tests --turn 1 --json
```

In Python, iterate over `Session("tests").events(detail="full")`. In MCP, call
`events(session="tests", detail="full")`. Save the last `seq` as `after` for
the next page. Keep the same detail level while paging.

Pair `tool_call` and `tool_output` by session, turn and `data.call_id`.
Codex protocol can emit `tool_output_delta` while a command runs. Deltas may
cover only part of the output. Use the final result when available. Claude,
Codex and Antigravity expose different details on `exec` and `protocol`.
PTY sessions keep their existing hook-based journal. See
[`agp prime output-schemas`](src/agport/skills/agent-port/references/output-schemas.md#managed-events-version-1)
for the event fields, limits and provider differences.

Read `usage` on the turn returned by `wait --json` for token counts and, when
reported, cost. Per-call usage can be partial. `agp context` estimates how
much of the context window is occupied.

**Privacy.** The default `summary` view hides tool arguments and results.
The daemon saves bounded detail in plaintext even if you only read summaries.
Commands, file contents and tool responses can contain secrets. AGP redacts
known endpoint and named MCP credentials and common credential fields on a
best-effort basis. Set `AGP_TURN_EVENT_BYTES=0` before starting the daemon
to omit new tool payloads. Treat all tool output as untrusted data.

## Check context and compact a session

```sh
agp context reviewer --json
agp compact reviewer --wait
agp context reviewer
```

`context` reads the last observed token counts without sending a prompt,
spending model quota or adopting an external session. It also accepts
`claude:ID`, `codex:ID` and `agy:ID` for operators. Look for `context` in
`show --json`, `overview --json`, and the dashboard. The reading can lag
an active turn. Compare its `turn` and `observed_at` with the latest activity.

```json
{
  "session": "abc123def456", "turn": 7,
  "used_tokens": 142000, "window_tokens": 258400,
  "remaining_tokens": 116400, "used_percent": 54.95,
  "estimated": true, "source": "codex_usage", "observed_at": 1764800123.0
}
```

Counts estimate current occupancy from the latest provider measurement.
Antigravity estimates tokens from its most recent model step and leaves
the context window unknown. Codex reports the most recent request's total. Claude usage includes
cached input and output from the latest main assistant response. The
model's full window can exceed Claude's auto-compaction threshold. A
Claude `/context` report uses the effective window when available. External
and PTY sessions rely on the transcript tail, which can omit the window
or all usage. Unknown fields are null. Never assume a missing count is zero.

Use `compact` when you want the provider to summarize earlier history
and continue the same managed conversation. This can consume quota and
lose details. Save important decisions and file paths first. On Claude
you can specify what to keep.

```sh
agp compact tests --instructions 'Keep the failing test names and reproduction steps.' --json
```

Without `--wait` this starts a numbered turn. Save `id` and `turn` and
poll with `agp wait ID --turn N --json`. A successful compaction returns
`operation: "compact"` and `answer: "Context compacted"`. It uses the
usual job limit, runtime limit and interrupt handling. Output schemas
apply again on the next regular prompt.

Compaction requires an idle managed Claude or Codex session with history
on `exec` or `protocol`. For Codex `exec`, AGP briefly resumes the same
thread through the Codex app server. Subsequent prompts still use `exec`.
Use the original terminal for interactive sessions. AGP never compacts
on a threshold of its own. Provider auto-compaction still applies.

## Search conversations

Find a session by something you or the agent said, even if the session has
closed. Search reads the local AGP journal and saved or open Claude Code and
Codex transcripts on demand. It keeps no search index and never starts a
provider or adopts a session.

```sh
agp search "authentication bug"
agp search "migration" --provider claude --since 7d --cwd ~/python
agp search "retry" --open --limit 5 --json
agp search "review" --managed
```

Matching is literal and case-insensitive. Results show the latest matching
prompt, managed correction or reply per conversation, newest first. The default limit is 20,
up to 100. Tool events and private reasoning are excluded. Results can still
contain sensitive conversation text.

- `--cwd` includes subdirectories. `--since` filters individual messages by
  age (`30m`, `4h`, `7d`, `2w`) or ISO date/time. Native records without a
  usable timestamp use the transcript modification time.
- `--open` includes idle managed sessions and open native sessions.
  `--managed` restricts the scan to AGP journals.
- In JSON, `id` identifies the session. Use `source`, `ref` and `after` to
  read from the matching message. For `managed`, run
  `agp logs "$ref" --after "$after" --limit 5`. For `native`, run
  `agp inspect "$ref" --after "$after" --limit 5`. A match from before
  adoption can have a native `ref` and a managed `id`.

Python operators can use `Client().search("migration", since="7d", cwd="~/python")`.
MCP searches only managed sessions by default. An operator can opt into
native history with `agp mcp --native`. Managed agents can search only
their descendants' AGP journals.

## Pick up a session from Claude Code, Codex or Antigravity

You can start agents as usual in their own terminals. On the same host and
under the same OS account, run

```sh
agp ls                            # open managed and external sessions
agp ls --managed                  # only open sessions managed by this port
agp ls --all                      # also include closed managed sessions
agp discover                      # only open native sessions outside this port
agp discover --all --json         # include saved native conversations
agp discover --provider claude
agp discover --provider agy --all
agp dashboard --native            # opt in to observing open native sessions
```

For scripts that expect managed fields like `turn` and `backend`, use
`agp ls --managed --json`. Add `-a` to include closed sessions. Managed
agents can only list their descendants. Python's `Client().list()` and MCP
`list` still return managed sessions by default. Operators can use
`Client().list(native=True)` for the same view as `agp ls`.

Copy a native ID from `agp ls` or `agp discover`. Look for the provider prefix
`claude:`, `codex:` or `agy:`. A unique prefix of the UUID (at least six
characters) also works after the colon. For example, with your own ID in
`ref`, you can read the transcript without sending a message.

```sh
agp inspect "$ref" --limit 10
agp inspect "$ref" --follow        # Ctrl-C detaches
agp inspect "$ref" --after 0 --json
```

Inspection shows prompts, assistant messages and recognized tool names.
Providers can buffer those records. A newly opened session may have no
transcript until its first message. The default page covers up to 30 events
from recent history (the final 4 MiB for Claude and Codex).
Pass the JSON page's `cursor` to `--after` to read forward.
Claude and Codex cursors are byte offsets. Antigravity uses step cursors.
With `--follow --json`, each line is an event and `seq` is its cursor.

Antigravity 1.6 discovery reads `~/.gemini/antigravity-cli/`. AGP checks
writer locks under `presence/`, workspace metadata in
`conversation_summaries.db` and completed steps in `conversations/ID.db`.
It reads recognized prompt, reply, tool name and usage fields only. This is
a best-effort view of the CLI's local storage format. A new conversation can
appear before its metadata is saved. An external `agy:` wait uses an idle
summary and the last visible reply. Close an open Antigravity session in
its original terminal before sending to it from AGP.

### Wait for an external reply

Use the provider-prefixed ID from `agp ls` or `agp discover --all`. These
waits only read local transcripts. They leave the original client in control
and never adopt a session, send a prompt or start a provider.

```sh
agp wait "$ref" -t 120                    # current turn or latest recorded result
agp wait "$ref" --next -t 120 --json      # first completion after the wait starts
agp wait "$ref" --after "$cursor" -t 120  # first completion after an inspect cursor
agp wait "$codex_ref" --turn-id "$turn_id" --json
```

By default the CLI prints the final answer. In JSON, check `status`, `answer`,
`error`, `attribution` and `evidence`. A native Codex `turn_id` is a string.
Managed turns still use numeric `--turn N`. A saved conversation with no
matching result returns an error. Use `--next` to wait for future activity.

Use a timeout when the provider may buffer its transcript or require user
input. Exit 124 leaves work running. With `--json`, keep the returned
`turn_id` or `after` for another read. A cursor selects a position in
the transcript, so verify who sent the prompt if several people or agents
share the session. Inspect an uncertain result before sending anything else.

### Send to a native ID

Use the same command for a managed ID, a name or a provider-prefixed ID.
For example, set `ref` to a `claude:...`, `codex:...` or `agy:...` reference you want to continue.

```sh
agp send "$ref" "Where did we leave off?" --json
```

| What AGP finds | What happens |
| --- | --- |
| Already managed by this port | Send to that session, keeping its backend and turn counter. |
| Saved conversation with an available workspace | Adopt it with the provider's default backend, then resume it in its original directory. |
| Open Claude Code session with a local inbox | Post a peer message to the running process. No adoption or second Claude process. |
| Open thread loaded on the local Codex daemon | Start a turn or steer the current one through the existing daemon. |
| Uncertain ownership or unavailable live input | Leave ownership unchanged. Check the original client. |

For managed turns, including automatic adoption, save the returned `id` and
`turn` for `agp wait ID --turn N`. Without `--json`, the command prints the
managed ID. You can also use `--wait` to get the final answer.
Live Codex replies contain `action` and `turn_id`. Live Claude returns a posting result.
To post once and collect a reply in the same command, run

```sh
agp send "$ref" "Summarize what remains" --wait --timeout 120 --json
```

AGP saves the transcript position before sending so fast replies are visible.
Live sends require `--wait` when you give a timeout. AGP never replays a send.

- **Codex** uses the turn ID returned by the existing daemon. A steered turn
  can include work that began before your prompt. AGP returns the turn's
  final message and reports interruptions separately.
- **Claude** exposes no peer delivery receipt. AGP looks for a new visible
  reply with `end_turn`, or a new answer followed by a busy-to-idle
  transition. For an already busy inbox, it also requires a matching prompt
  or peer record. A missing match can time out. Attribution is always
  `inferred` with `confirmed: false` for a live Claude send. Check the original
  session when several messages may be in flight.

### Message a running Claude session

Use the full `claude:` ID from `agp ls` or a unique prefix. Check
`live_transports` in discovery JSON for the transports Claude registered.

```sh
agp discover --provider claude --json
agp send "$ref" "How is the review going?" --json
agp inspect "$ref" --follow
```

By default AGP posts to Claude Code's [local inbox](https://code.claude.com/docs/en/cross-session-messaging#the-sessions-inbox-socket).
This works for interactive and background sessions. Claude handles incoming
messages under its own permissions and can hold or drop them. AGP does not read
Claude's messaging tokens. The registration and message formats can change
between Claude versions.

`action: posted` with `confirmed: false` means the local write succeeded.
There is no delivery receipt or managed turn number. Look for an answer with
`agp inspect` or check the original client before retrying. Claude can record the
incoming peer message as metadata that `inspect` omits. Use the original
terminal to interrupt Claude.

On Linux, if you intend to type directly into an idle Claude pane in tmux, run

```sh
agp send "$ref" "Summarize your progress" --tmux
```

**Claude treats tmux input as typed by the user.** This is an explicit choice
for one send. AGP never switches to tmux after an inbox attempt. It checks the
registered pane, foreground process, empty prompt and rendered draft before
pressing Enter. Use a single short line of plain text that fits the pane.
Leave the pane untouched during delivery. If a check fails after pasting,
inspect the draft before sending anything else.

### Choose a name or backend before sending

Explicit adoption is optional. To configure a saved session, find it in
`agp discover --all --json` with `adoptable: true`. The `adopt` command
registers it without starting inference or copying the transcript. Add
`--skill DIR` for each skill to assign on first adoption.

```sh
id=$(agp adopt "$ref" -n inherited --backend protocol)
agp send "$id" "Where did we leave off?" --wait
agp attach "$id"
```

On the first send, the native CLI resumes the conversation with agent-port's
normal tool configuration. The managed journal starts at adoption. You can
still use `agp inspect "$ref"` for earlier messages. Repeating adoption in the
same port returns the existing managed ID. Closing it releases the registration.

An open or unverified owner blocks adoption. Agent-port checks for an owner
again before restarting an adopted process. Keep a single writer per conversation. These
checks cannot prevent a different process from starting at the same instant.
If a process has a different PID namespace or lacks access to a registry,
run agent-port on the provider's host. Use the same `CLAUDE_CONFIG_DIR` and
`CODEX_HOME` as the original CLIs when starting the daemon.

### Control a loaded Codex thread

Use a `codex:` ID for a thread loaded on the local
[Codex app-server](https://learn.chatgpt.com/docs/app-server).

```sh
agp send "$ref" "Focus on the failing test"
agp interrupt "$ref"
```

With a live external `codex:` reference, `send` starts a turn if idle or steers the current
turn. It returns an acknowledgement and native turn ID. Observe progress with
`agp inspect "$ref" --follow`. These calls use the existing server's permissions,
run outside the managed job pool, and never start another server to take over.
A writer lock can also belong to a separate client outside that daemon.
Use that client for live input, or release the session and send to the same reference.

### Native access for agents

```python
from agport import Client

client = Client()
for row in client.discover(all=True):
    print(row["id"], row["status"], row["cwd"])

# For an operator-selected native reference
history = client.inspect(ref, limit=10)
result = client.send(ref, "Summarize what remains")
if "turn" in result:
    answer = client.wait(result["id"], turn=result["turn"], timeout=60)
elif "turn_id" in result:
    print(result["action"], result["turn_id"])
else:
    print(result["action"], result["transport"], result["confirmed"])
```

Use `client.wait(ref, timeout=120)` for a read-only wait. Optional selectors
include `next=True`, `after=cursor` and `turn_id=codex_turn_id`. To send and
collect a result, use `client.send(ref, prompt, wait=True, timeout=120)`.
Pass `allow_live=False` to `client.send` to require a managed turn.
`client.native_send(ref, prompt)` targets an open Claude inbox or live Codex thread
without adopting. `client.native_interrupt(ref)` targets live Codex only.
`client.send(ref, prompt, tmux=True)` selects direct terminal input for Claude.
A trusted external supervisor can use `agp mcp --native`
to include native history in `search`, enable native IDs in `send` and `wait` and add `discover`, `inspect`, `adopt`,
`native_send` and `native_interrupt`.
That option grants access to other projects' conversations, Claude inboxes and
live Codex threads. MCP does not expose tmux input. Native access is off by default.
Managed children never get those
tools. The dashboard also requires explicit `--native` to include external
sessions, including in snapshot files.

**Compatibility.** Discovery reads local Claude Code session registrations
and project transcripts, plus Codex writer locks and session rollouts.
These formats can change. Coverage is local and excludes cloud-only sessions,
archived Codex rollouts and nested Claude subagent logs. Verified on Linux
with Claude Code 2.1.346 and Codex CLI 0.177.3.

## Delegate from an agent

Agent-port supplies an `agp` MCP server to each managed provider turn. For
example, give a Codex session this prompt in a trusted repository with both
CLIs configured.

```sh
agp new codex -n lead -p 'Use the agp MCP tools to create a Claude child.
Ask it to review the last commit for compatibility problems without editing.
Wait for the result, check the most important claim yourself and report back.'
agp ls --managed --json
agp wait lead
```

An existing external agent can run `agp mcp` as a stdio server. Use the absolute
path from `command -v agp` in your MCP client's configuration.

```json
{
  "mcpServers": {
    "agp": {"command": "/absolute/path/to/agp", "args": ["mcp"]}
  }
}
```

A standalone MCP server has the operator's access to the whole port. Only attach it
to a trusted client. The injected version scopes its tools to descendants of the
calling session. Each child inherits the parent's working directory unless it
requests a new worktree. Without a worktree, concurrent edits share the same files.

| MCP tool | Purpose |
| --- | --- |
| `prime` | Read the agent guide as Markdown. Pass a `topic` for one reference. |
| `providers` | Inspect backends, defaults and CLI installation. Set `check=true` to check versions and login or key presence. |
| `list_mcp` | List alias names, transports and approvals. Operator only. |
| `new` | Choose `provider` and optionally `backend`, `prompt`, `name`, `model`, `worktree`, `effort`, `instructions`, `skills`, `mcp`, `output_schema` (object), `max_runtime`, `max_children`, `add_dirs`, `endpoint` and `allow_endpoints`. Standalone clients can pass `skill_mode`, an absolute `cwd`, `base_url`, `api_key_env` or `api_key_file`. |
| `read_skill` | Read an assigned `SKILL.md` by `name` or a supporting file by relative `path`. Available only for workers with `skill_mode="mcp"`. |
| `list`, `show` | Discover sessions and inspect state. Pass `session` as an ID or active name to `show`. |
| `overview` | Get a bounded page of session summaries. Set `attention` to focus on potential problems. |
| `report` | Publish an update for the calling agent's current turn. Available in injected MCP only. |
| `search` | Find a literal `query` in visible prompts and replies. Filter by `provider`, `cwd`, `since`, `open` and `limit`. |
| `send` | Start, steer or queue a `prompt`. Check `action` and save `turn`. Pass `new_turn=true` to require idle or `turn=N` to require a running turn. |
| `steer` | Correct a running PTY or Codex/Claude protocol prompt. Pass `session`, `prompt` and optionally the active `turn`. Check `steers` on the result of `wait`. |
| `queue` | Reserve a separate turn or start if idle. Pass `session`, `prompt`, optional active `turn` and optional `effort`. Wait on the returned turn. |
| `context` | Read estimated context usage for a `session`. Native IDs require operator MCP with `--native`. |
| `compact` | Start a manual compaction turn for a managed Claude or Codex `session`. Claude accepts optional `instructions`. |
| `wait` | Pass `session` and managed `turn`. With `--native`, use a native ID and optional `turn_id`, `next` or `after`. On `running` or `queued`, repeat with the returned cursor and turn ID if present. |
| `events` | Read a page from `session`. Pass `detail="full"` for structured events. Continue with the last `seq` as `after`. |
| `diff` | Read Git status and tracked changes against HEAD, up to 250,000 characters. |
| `interrupt` | Cancel a turn. Add `tree: true` to include descendants. |
| `close` | Archive a stopped session after closing its children. |

Provider trust and permission settings can prevent tool use. The CLI and SDK
also accept `AGP_PARENT` for tools invoked by a supervised process.

## Python

```python
from agport import Session, TurnError

lead = Session.create("codex", backend="protocol", effort="high", max_runtime=600)
reviewer = lead.spawn(
    "claude",
    backend="exec",
    max_children=0,
    instructions="Review only.",
    prompt="Read the tests and identify one missing case.",
)
print(reviewer.id)  # save this to reconnect later

try:
    review = reviewer.wait(timeout=300)
except TimeoutError:
    print("Still running", reviewer.id)
except TurnError as exc:
    print(exc.turn["status"], exc)
else:
    number = lead.send(f"Verify the reviewer's finding.\n\n{review}", effort="medium")
    print(lead.wait(turn=number, timeout=300))
```

Reconnect with `Session(id_or_name)`. Use `session.info()`, `session.diff()`,
`session.interrupt(tree=True)`, and `session.close()`. A handle remembers the last
turn it sent. A fresh handle waits for the current or most recent turn. A wait
timeout leaves the worker running. Use `Client().wait(id, turn=number)` for the
full record, including failed and interrupted turns.

`session.send(text)` returns the turn number after starting, steering or
queueing work. Use `new_turn=True` to require idle. `Client().send(id, text)`
returns the full receipt. `session.steer("Focus on the failing test", turn=number)`
returns a delivery receipt. `session.queue("Review the patch", turn=number)`
returns a reservation. Both remember the returned `turn` for `session.wait()`.
Use `Client().wait(session.id, turn=number)` to inspect `steers` on the original turn.

Use `session.context()` or `Client().context(id)` for the latest token
estimate. `number = session.compact()` returns the new turn number for
`session.wait(turn=number)`. For the full result in one call, use
`Client().compact(id, wait=True, timeout=120)`. Pass `instructions=` for Claude.

```python
for event in reviewer.events(after=0, follow=True):
    print(event["seq"], event["kind"], event["text"])
    if event["kind"] in {"completed", "interrupted", "failed"}:
        break
```

## Observe and control

| Command | Behavior |
| --- | --- |
| `agp ls` | List open managed sessions and open local Claude Code and Codex sessions. |
| `agp overview --json` | Check progress and issues across sessions. Add `--attention` for issues only. |
| `agp ls --managed` | Limit the list to sessions managed by this port. |
| `agp ls -a` | Include closed managed sessions. Works with `--managed`. |
| `agp search "text"` | Find the latest matching message per conversation, including saved history. |
| `agp show ID` | Print IDs, provider, backend, process ID, model override, parent, workspace and latest state. |
| `agp send ID - --wait` | Read a prompt from stdin and print the final answer. |
| `agp wait ID --turn 2 --json` | Read a particular turn, even after later turns finish. |
| `agp logs ID --after 42 --limit 50 --json` | Read journal entries in order. Omitting `--after` returns the tail. |
| `agp attach ID --json` | Replay then follow events as newline-delimited JSON across turns. Add `--detail full` here or on `logs` for tool calls, results and usage. |
| `agp interrupt ID --tree` | Interrupt a whole session tree. Send a new prompt to continue. |
| `agp close ID` | Release the name. Keep the journal, native history and files. |
| `agp start`, `agp status`, `agp stop` | Manage this user's background daemon. |

Wait commands exit 0 on success, 1 on error or interruption, and 124 on timeout.
Use `agp COMMAND --help` for flags. Prompt size is capped at 250,000 characters.

Run `agp dashboard` and open the secret loopback URL it prints. The dashboard
shows the session tree and up to 100 recent events per selection. Keep the
URL private. `agp dashboard --snapshot sessions.html` writes a self-contained
copy, **including transcripts for archived sessions**. The file must not already
exist.

For a remote dashboard on port 8765, run
`ssh -N -L 127.0.0.1:8768:127.0.0.1:8765 your-host` on your laptop.
In the printed URL, change only the port to `8768`. Keep the private path
and trailing slash. With agport 0.3.2 and earlier, use matching ports on both ends.

## How it works

```text
CLI / Python / MCP  ── private FIFO ──▶  local daemon  ──▶  SQLite journal
                                            │
                               managed provider processes
                                ┌───────────┼───────────┐
                              exec       protocol      pty
```

- **Codex protocol** uses [app-server](https://learn.chatgpt.com/docs/app-server)
  over stdio. The adapter starts or resumes a thread, sends the turn and
  journals tool starts, output deltas, completed items and usage. By default it requests workspace-write with
  [automatic review](#automatic-permission-review). With `--permission-mode default`
  AGP omits sandbox, approval policy and reviewer overrides.
  The process-local [MCP configuration](https://developers.openai.com/codex/config-reference)
  sets `default_tools_approval_mode = "approve"` on the injected `agp`
  server and named servers with explicit tool approval. Interactive escalation
  requests are declined. User configuration files are left untouched.
- **Claude exec and protocol** use [programmatic mode](https://code.claude.com/docs/en/headless)
  with structured output and `--resume`. Agent-port allows the injected
  `mcp__agp__*` tools and explicitly approved server tools. Other actions follow Claude's headless permissions.
  Check `agp logs` for tool denials.
- **Persistence** records the provider's session ID, prompts, messages, bounded
  tool details and outcomes locally. Native transcript storage is still required for
  continuation. If the provider rejects a resume, the turn fails visibly.
  The daemon never automatically replays an interrupted prompt.
- **Process cleanup** releases a session's worker after an interrupt, failure
  or close. Daemon shutdown also releases idle workers. The next send resumes
  by native ID when available. `AGP_MAX_JOBS` also bounds resident workers.
  When capacity is needed, the least recently used idle worker is released.
  The session and its history remain available.
- **Worktrees** use a new `agp/<id>` branch from committed HEAD, excluding
  uncommitted changes. Inspect the path with `agp show`. After saving or merging
  the work, use `git worktree remove <path>` from the repository. Agent-port
  never removes worktrees or branches automatically.

## Operating boundaries

Use one port per trusted OS account. The daemon inherits its startup environment,
including PATH and any configured provider credentials. It runs native CLIs
under that account. Agent-port does not parse provider credential stores or make
inference requests itself. Provider terms, usage limits and costs still apply.

The default `AGP_HOME` is `~/.agent-port`. Use a private local directory
(mode 0700) outside the project. Journal contents, error messages, temporary
RPC files and snapshots may contain sensitive text. The database is plaintext.
Each named pipe carries only small request identifiers or completion signals.
Payloads live in caller-owned temporary directories under the port.

| Startup variable | Default | Scope |
| --- | ---: | --- |
| `AGP_ALLOW_BYPASS` | unset | Set to `1` to permit explicit `bypass` requests for coding providers and Antigravity's `always-proceed` preset. |
| `AGP_MAX_DEPTH` | 3 | Delegation levels below a root. Set to 0 to disable children. |
| `AGP_MAX_CHILDREN` | 8 | Open direct children per parent |
| `AGP_MAX_JOBS` | 16 | Simultaneous provider turns, including supervisors |
| `AGP_EVENT_BYTES` | 65536 | JSON bytes per structured detail payload, from 512 to 524288. |
| `AGP_TURN_EVENT_BYTES` | 1048576 | Total detail payload bytes per turn, from 512 to 67108864. Use 0 to keep summaries and turn totals only. |
| `AGP_RAW_EVENTS` | unset | Set to `1` to include redacted source tool records in detail where available, within the same limits. |

Concurrency and delegation limits reject excess requests immediately.
[Session budgets](#limit-token-use-and-cost) are optional and depend on provider reports.
Descendant scoping, Git worktrees and these limits are coordination
features. Code with shell access under the same UID can access other sessions
and files. Use OS isolation for untrusted workloads. If the daemon is forcibly
killed, check for orphan processes before resuming. On restart, unfinished
turns become interrupted.

## Development

The [maintenance index](agent-self-help/llms.md) maps common changes to
source files and tests. Start with the [feature matrix](agent-self-help/feature_matrix.md)
to compare provider and backend behavior.

From a source checkout, install in editable mode and run the offline suite.

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

The integration suite runs isolated daemons and executable protocol fixtures
for all three providers. It requires Git and makes no live model calls. The Codex
app-server protocol is experimental. Check compatibility after CLI upgrades.

### Live delegation check

The separate smoke test requires Codex and Claude Code to be installed and signed in.
It uses real provider quota. It asks Codex to delegate to Claude, then Claude
to delegate to Codex. The test checks the parent IDs, MCP calls, and final file
contents in a disposable Git worktree. The provider CLIs may keep their own
session history.

```sh
AGP_LIVE_TESTS=1 python tests/live_delegation.py -v
```
