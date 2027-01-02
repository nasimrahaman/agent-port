# Feature matrix

[Guide index](llms.md) · [Provider internals](providers.md) · [Native sessions](native_sessions.md)

Start here to distinguish a missing capability from a setup problem. The tables describe this checkout. [`common.capabilities()`](../src/agport/common.py) and [`ADAPTERS`](../src/agport/adapters.py) drive `agp providers --json`. Add `--check` to probe installed CLIs, versions and authentication in the daemon's environment.

## Managed sessions

A bold backend is the default. **Busy send** describes a plain `send` while a prompt is running. **Turn effort** means a one-turn override. **Schema** means `output_schema` on a regular prompt. **Token cap** gives the earliest advertised enforcement point for a token budget.

| Provider | Backend | Reuse worker | Busy send | Turn effort | Schema | Compact | Token cap | USD cap |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| Codex | exec | No | Queue | Yes | Yes | Yes | Turn end | No |
| Codex | **protocol** | Yes | Steer | Yes | Yes | Yes | Model | No |
| Codex | pty | Yes | Steer | No | No | No | No | No |
| Claude | **exec** | No | Queue | Yes | Yes | Yes | Estimate | Native |
| Claude | protocol | Yes | Steer | Yes | Yes | Yes | Estimate | Native |
| Claude | pty | Yes | Steer | No | No | No | No | No |
| Antigravity (`agy`) | exec | No | Queue | Yes | Yes | No | Model | No |
| Antigravity (`agy`) | **protocol** | Yes | Queue | Yes | Yes | No | Model | No |
| Antigravity (`agy`) | pty | Yes | Steer | No | No | No | No | No |
| Echo | **exec** | In process | Reject | No | No | No | No | No |

- All coding backends support resume, standing instructions, launch effort, extra directories, named MCP servers, skills and explicit queueing. Echo accepts runtime and child limits. Its in-process response makes a busy conflict rare.
- `exec` and `protocol` expose structured events and tolerate [stray diagnostics on stdout](providers.md#provider-stdout). `pty` supports interactive attachment during a running turn. All coding backends can report context when measurements exist. Missing readings are normal.
- Reuse means eligible for reuse. Endpoints, effective launch settings, interruption or idle eviction can force a new process. A USD cap relaunches Claude even on `protocol`.
- A valid effort override while busy, or an active compaction, routes plain `send` to the queue. For explicit guards and delivery states see [managed sessions](managed_sessions.md). Only Claude accepts compact instructions.
- **Model** means AGP checks usage as model reports arrive. Claude estimates from assistant events and reconciles results. Codex exec can exceed a cap before completion. See [events and budgets](events_and_budgets.md).

## Foreground runs

All three coding providers support [one foreground turn](architecture.md#foreground-execution) on `exec` or `protocol`. `capabilities()` reports `foreground`, `continue_session` and `ephemeral` per backend. Native skills, named MCP servers, schema and per-turn budgets follow the managed matrix. There is no PTY, worktree setup, child supervision or shared budget. Echo runs offline, with no native ID.

| History control | Codex | Claude | Antigravity |
| --- | --- | --- | --- |
| `--resume NATIVE_ID` | Both | Both | Both |
| `--continue` | Both | Both | Both |
| `--ephemeral` | New threads only | Exec only | Reject |

## Provider-specific controls

| Control | Codex | Claude | Antigravity |
| --- | --- | --- | --- |
| Default permission request | `auto` | `auto` | `auto` |
| Other modes | `default`, `workspace`, `bypass` | `default`, `workspace`, `bypass` | `default`, `workspace`, `bypass`, `accept-edits`, `plan` |
| Effort levels accepted by AGP | `none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `max`, `ultra`, `persistent` | `low`, `medium`, `high`, `xhigh`, `max` | `none`, `low`, `medium`, `high`, `xhigh`, `max` |
| `workspace_policy` | `workspace-write` | `accept-edits` | `accept-edits` |
| `builtin_tools` selection | Reject | Yes | Reject |
| `approved_tools` preapproval | Reject | Built-ins | Permission rules |
| `allowed_tools_effect` | None | `select_and_approve` | `approve` |
| Other provider permission rules | — | `disallowed_tools` | `sandbox`, `disallowed_tools`, `tool_permission` |
| `--no-agp-tools` on `new` | Yes | Yes | Yes |
| Native skill delivery | App-server extra roots, private copies for plain Markdown | Private plugin | Extra workspace |
| Named MCP header references, per-tool approval and filtering | Yes | Yes | Yes |
| Opt-in `strict_mcp` | Reject | Yes | Reject |
| Raw `mcp_config` file via session API | — | — | Yes |
| Open external session input | Loaded thread on local daemon | Peer inbox or explicit tmux | Exit original CLI first |
| Live external interrupt | Active loaded turn | Original terminal | Original terminal |

The [child inheritance table](managed_sessions.md#what-a-child-inherits) explains how parent settings narrow these choices. Provider permission rules and named MCP tool filters apply at different layers. Check [MCP and skills](mcp_and_skills.md) and [permissions and endpoints](permissions_and_endpoints.md) before extending either. Sending to an open external session retains the original client's policy.

## Recheck the matrix offline

Run with the checkout installed. This reads declarations without contacting a daemon or a model.

```sh
python - <<'PY'
from agport.common import capabilities

for name, provider in capabilities().items():
    for backend, caps in provider["backends"].items():
        print(name, backend, "default" if provider["default"] == backend else "")
        print({k: caps[k] for k in (
            "persistent", "steer", "queue", "turn_effort", "compact",
            "budget_enforcement", "permission_modes", "effort_levels", "session_options",
        )})
PY
```

Cross-check runtime behavior in [test_backends.py](../tests/test_backends.py), [test_steering.py](../tests/test_steering.py), [test_options.py](../tests/test_options.py) and [test_budgets.py](../tests/test_budgets.py). Defaults and limits should be tested alongside both supported and rejected combinations.
