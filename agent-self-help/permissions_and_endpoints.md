# Permissions, credentials and readiness

[Guide index](llms.md) · [Provider matrix](feature_matrix.md) · [MCP and skills](mcp_and_skills.md)

Use this page when a CLI works in the shell but fails under AGP, when a child gets different access, or when changing how a worker receives credentials. Start with the smallest observable difference.

| Symptom | First check | Test |
| --- | --- | --- |
| The shell can find the CLI but `providers --check` says `missing_cli` | The daemon's `PATH` drives [`capabilities`](../src/agport/common.py). Check which installation and daemon you're talking to. | [`test_readiness.py`](../tests/test_readiness.py) |
| The turn completed but auto review was unavailable | Compare `permission_mode`, `effective_permission_mode` and `permission_fallback` on the specific turn. | [`test_permissions.py`](../tests/test_permissions.py) |
| A profile worked until a child switched providers | Trace the qualified grants in [`endpoints.select`](../src/agport/endpoints.py). | [`test_child_inheritance_grants_and_mcp`](../tests/test_endpoints.py) |
| A long-lived worker keeps using old settings | Check the reload path and [`Worker.reusable`](../src/agport/providers.py). Compare file-backed values with variables inherited at daemon startup. | [`test_hot_reload_running_turn_and_reused_worker`](../tests/test_endpoints.py) |
| Only one MCP tool is missing | Compare the operator's alias, the session filters, and provider approval rules. | [`test_mcp_controls.py`](../tests/test_mcp_controls.py) |

## Follow one permission decision

1. [`validate_options`](../src/agport/options.py) checks the selected backend's options and provider modes. [`Store.create`](../src/agport/store.py) pins the mode for new, adopted and implicitly adopted coding sessions. Omission requests `auto`. An explicit `default` leaves the mode to the CLI. This matters when an operator has configured a read-only Codex profile.
2. Same-provider children inherit the mode. They cannot change it. Cross-provider children start with the target's AGP default. The parent cannot grant bypass just by passing a flag to a child.
3. [`check_bypass`](../src/agport/permissions.py) checks the daemon's `AGP_ALLOW_BYPASS` for `bypass` and Antigravity's `always-proceed`. [`Port.send`](../src/agport/daemon.py) checks again before dispatch, so a saved session cannot retain a revoked daemon grant. Live messages to external sessions leave their client's permissions in effect.
4. [`providers.py`](../src/agport/providers.py) and [`agy.command`](../src/agport/agy.py) translate the request. [`Store.start`](../src/agport/store.py) initializes tracked modes with `effective_permission_mode="unknown"`. `Port.run_turn` records evidence through `Store.emit`. Keep evidence scoped to the current turn, especially after resume, worker reuse or a process restart.

### Where evidence comes from

`agp providers --json` describes the requested workspace policy in `workspace_policy`. Check the turn for evidence of the actual mode. For provider tool controls, `allowed_tools_effect` explains legacy behavior. Prefer separate `builtin_tools` and `approved_tools` for new callers. Claude persists an empty approval list with a selection to prevent child sessions from adding grants. [Tool control tests](../tests/test_tool_controls.py) cover both launch paths and inherited settings.

| Provider | Evidence and traps |
| --- | --- |
| Codex | `Codex.start` reads the protocol reply. `workspace` and `bypass` both use `never` approvals, so confirm the sandbox too. AGP rejects an unconfirmed explicit workspace or bypass policy here before sending the prompt. `auto` requests workspace write with on-request approvals and automatic review. A user reviewer is evidence of fallback. |
| Claude Code | Look for a reported mode on init, a stop hook or a current transcript record. `permissions.claude` maps `acceptEdits` to a requested `workspace`. A fallback can coexist with a successful answer. |
| Antigravity | `init.permission_mode` describes a tool setting. `Antigravity.observe_stderr` and `permissions.agy_fallback` recognize explicit auto fallback messages. Without evidence the mode can remain unknown. Headless tool denials can fail a turn even when the process exits successfully. |

For Codex sandbox failures, [`check_command` and `rollout_error`](../src/agport/permissions.py) distinguish a host startup failure from an ordinary tool denial. A transcript diagnostic must match a shell call from this turn. Keep generic failures separate. Never retry a potentially executed prompt just to test another permission mode.

## Follow one credential

- **At creation** [`Endpoints.validate`](../src/agport/endpoints.py) validates a direct root configuration or a named profile. An explicit same-provider selection is inherited. A different profile requires a grant such as `codex:review`. A child can pass on a subset of grants. An implicit provider default cannot silently grant access across providers, even if added after creation.
- **Before each turn** `Endpoints.read` loads the private `AGP_HOME/config.toml`, shared by provider profiles and the MCP registry. `Endpoints.for_session` resolves the selection and `Endpoint.require_key` catches missing credentials. [`private_file`](../src/agport/config.py) checks ownership, permissions, file type and size on the opened descriptor. Editing a profile or rotating a key file can change the next launch. Exporting a variable in a different shell leaves the daemon's environment unchanged.
- **At launch** `Endpoints.environment` strips known credential references and other providers' credential variables. `resolve` translates the selected credentials into native provider settings. A configured profile can change authentication even if the user has also signed into the CLI. See the [gateway examples](../README.md#api-gateways-and-keys) for supported fields.
- **At logging** the session stores selectors and references. Resolved values stay in the transient `Endpoint` and worker inputs. Check outgoing arguments, inherited environment, temporary files, stderr, answers, journal detail and dashboard projections when adding fields. `Endpoint.redact` replaces exact known strings. It cannot recognize every transformed secret. Use synthetic values in tests.

## What a readiness check proves

[`Port.dispatch`](../src/agport/daemon.py) returns the capability declaration without a login probe on plain `providers`. With `--check` it shares one in-flight [`check_providers`](../src/agport/readiness.py) task across simultaneous requests. The next independent check probes again. Tests exercise bounded output, process-group cleanup, recognizable status responses and redaction.

`ready=true` for API-key mode checks local configuration, key presence and the CLI version. Authentication can be null. It gives no guarantee that a remote model, gateway or particular session override will work. Check `reason` first. A malformed shared configuration can affect several providers together.

Run the most relevant offline checks from the repository root with the project environment active.

```sh
PYTHONPATH=tests python -m unittest -v test_permissions test_endpoints test_readiness
```
