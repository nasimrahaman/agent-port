# agent-port

**tmux for coding agents.** Start a session, give it work, disconnect, and collect
the answer from a different process. Agents can do the same for their own children.

`agp` is a local Python daemon with a CLI, a Python client, a stdio MCP server,
and a read-only dashboard. It runs Claude Code and Codex through their native
interfaces. The core has no runtime dependencies outside Python.

## Try it in a minute

Use Python 3.10+ on a POSIX host with named pipes, file locks, and process groups.
Development and testing have been on Linux. From the checkout, run

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .

agp new echo -n scout -p "hello from another process"
agp wait scout
agp send scout "second turn" --wait
agp logs scout
agp close scout
```

The first session starts the daemon. The built-in `echo` provider returns its input
locally so you can test the whole path without signing in or spending tokens.
Run `python examples/supervise.py` for an offline parent and two children.

For real work, install the provider CLI on your PATH, authenticate through that
CLI, and use a project you trust. If you changed your environment after starting
the daemon, run `agp stop` before launching real work. Stopping interrupts all
active turns.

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

## Delegate from an agent

Agent-port supplies an `agp` MCP server to each managed provider turn. For
example, give a Codex session this prompt in a trusted repository with both
CLIs configured.

```sh
agp new codex -n lead -p 'Use the agp MCP tools to create a Claude child.
Ask it to review the last commit for compatibility problems without editing.
Wait for the result, check the most important claim yourself and report back.'
agp ls --json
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
| `new` | Choose `provider` and optionally `prompt`, `name`, `model`, `worktree`. Standalone clients can pass an absolute `cwd`. |
| `list`, `show` | Discover sessions and inspect state. Pass `session` as an ID or active name to `show`. |
| `send` | Submit a `prompt` to a `session`. Save the returned `turn`. |
| `wait` | Pass `session` and `turn`. Wait up to 15 seconds per call. Call again if the status is `running`. |
| `events` | Read a page from `session`. Pass the last `seq` as `after` to continue. |
| `diff` | Read Git status and tracked changes against HEAD, up to 250,000 characters. |
| `interrupt` | Cancel a turn. Add `tree: true` to include descendants. |
| `close` | Archive a stopped session after closing its children. |

Provider trust and permission settings can prevent tool use. The CLI and SDK
also accept `AGP_PARENT` for tools invoked by a supervised process.

## Python

```python
from agent_port import Session, TurnError

lead = Session.create("codex")
reviewer = lead.spawn("claude", prompt="Read the tests and identify one missing case.")
print(reviewer.id)  # save this to reconnect later

try:
    review = reviewer.wait(timeout=300)
except TimeoutError:
    print("Still running", reviewer.id)
except TurnError as exc:
    print(exc.turn["status"], exc)
else:
    number = lead.send(f"Verify the reviewer's finding.\n\n{review}")
    print(lead.wait(turn=number, timeout=300))
```

Reconnect with `Session(id_or_name)`. Use `session.info()`, `session.diff()`,
`session.interrupt(tree=True)`, and `session.close()`. A handle remembers the last
turn it sent. A fresh handle waits for the current or most recent turn. A wait
timeout leaves the worker running. Use `Client().wait(id, turn=number)` for the
full record, including failed and interrupted turns.

```python
for event in reviewer.events(after=0, follow=True):
    print(event["seq"], event["kind"], event["text"])
    if event["kind"] in {"completed", "interrupted", "failed"}:
        break
```

## Observe and control

| Command | Behavior |
| --- | --- |
| `agp ls -a` | Include archived sessions. Their IDs still work for inspection. |
| `agp show ID` | Print IDs, provider, model override, parent, workspace and latest state. |
| `agp send ID - --wait` | Read a prompt from stdin and print the final answer. |
| `agp wait ID --turn 2 --json` | Read a particular turn, even after later turns finish. |
| `agp logs ID --after 42 --limit 50 --json` | Read journal entries in order. Omitting `--after` returns the tail. |
| `agp attach ID --json` | Replay then follow events as newline-delimited JSON across turns. |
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

## How it works

```text
CLI / Python / MCP  ── private FIFO ──▶  local daemon  ──▶  SQLite journal
                                            │
                                 one process per active turn
                                  ┌─────────┴───────────┐
                            codex app-server       claude -p
                               JSON-RPC            stream-json
```

- **Codex** uses [app-server](https://learn.chatgpt.com/docs/app-server)
  over stdio. The adapter starts or resumes a thread, sends the turn and
  journals completed items. It asks for workspace-write with approval policy
  `never`. The process-local [MCP configuration](https://developers.openai.com/codex/config-reference)
  sets `default_tools_approval_mode = "approve"` only on the injected `agp`
  server. This lets Codex delegate without a prompt. Interactive escalation
  requests are declined. User configuration files are left untouched.
- **Claude Code** uses [programmatic mode](https://code.claude.com/docs/en/headless)
  with structured output and `--resume`. Agent-port allows the injected
  `mcp__agp__*` tools. Other actions follow Claude's headless permissions.
  Check `agp logs` for tool denials.
- **Persistence** records the provider's session ID, prompts, messages, tool
  names and outcomes locally. Native transcript storage is still required for
  continuation. If the provider rejects a resume, the turn fails visibly.
  The daemon never automatically replays an interrupted prompt.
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
| `AGP_MAX_DEPTH` | 3 | Delegation levels below a root. Set to 0 to disable children. |
| `AGP_MAX_CHILDREN` | 8 | Open direct children per parent |
| `AGP_MAX_JOBS` | 16 | Simultaneous provider turns, including supervisors |

Limits reject excess requests immediately. They do not cap total calls or
spend. Descendant scoping, Git worktrees and these limits are coordination
features. Code with shell access under the same UID can access other sessions
and files. Use OS isolation for untrusted workloads. If the daemon is forcibly
killed, check for orphan processes before resuming. On restart, unfinished
turns become interrupted.

## Development

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
```

The integration suite runs isolated daemons and executable protocol fixtures
for both providers. It requires Git and makes no live model calls. The Codex
app-server protocol is experimental. Check compatibility after CLI upgrades.

### Live delegation check

The separate smoke test requires both CLIs to be installed and signed in.
It uses real provider quota. It asks Codex to delegate to Claude, then Claude
to delegate to Codex. The test checks the parent IDs, MCP calls, and final file
contents in a disposable Git worktree. The provider CLIs may keep their own
session history.

```sh
AGP_LIVE_TESTS=1 python tests/live_delegation.py -v
```
