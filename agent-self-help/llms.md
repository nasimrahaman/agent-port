# Agent self-help for agent-port

Working on AGP? Pick one row, follow the code pointers, then run the linked tests.
For using AGP to delegate work, read the [bundled operating guide](../src/agport/skills/agent-port/SKILL.md) or run `agp prime`.
The [README](../README.md) has user-facing examples.

## Find the right subsystem

| Task | Read | First code stop |
| --- | --- | --- |
| Check whether a provider supports a feature | [Feature matrix](feature_matrix.md) | [`common.capabilities`](../src/agport/common.py) |
| Embed a one-turn worker or diagnose a foreground stream | [Foreground execution](architecture.md#foreground-execution) | [`foreground.arun`](../src/agport/foreground.py), [`test_foreground.py`](../tests/test_foreground.py) |
| Trace a request, diagnose the daemon or understand upgrades | [Architecture](architecture.md) | [`Port.dispatch`](../src/agport/daemon.py) |
| Debug a remote command, SSH error or remote path | [SSH requests](architecture.md#ssh-requests) | [`ssh.py`](../src/agport/ssh.py), [`test_ssh.py`](../tests/test_ssh.py) |
| Change creation, [child inheritance](managed_sessions.md#what-a-child-inherits), steering, waiting or cancellation | [Managed sessions](managed_sessions.md) | [`Port.send`](../src/agport/daemon.py), [`Store`](../src/agport/store.py) |
| Inspect a queued turn in SQLite or migrate an existing journal | [Storage](storage.md) | [`SCHEMA` and `SUMMARY`](../src/agport/store.py) |
| Debug a CLI invocation, worker reuse, PTY or provider response | [Providers](providers.md) | [`Worker`](../src/agport/providers.py) |
| Integrate another coding CLI | [Adding a provider](adding_a_provider.md) | [`ADAPTERS`](../src/agport/adapters.py) |
| Diagnose login, review mode, sandbox fallback or gateway credentials | [Permissions and endpoints](permissions_and_endpoints.md) | [`permissions.py`](../src/agport/permissions.py), [`endpoints.py`](../src/agport/endpoints.py) |
| Find, inspect, wait on, message or adopt an external conversation | [Native sessions](native_sessions.md) | [`native.scan`](../src/agport/native.py), [`Port.external`](../src/agport/daemon.py) |
| Expose an AGP tool, filter other MCP tools or assign a skill | [MCP and skills](mcp_and_skills.md) | [`mcp.catalog`](../src/agport/mcp.py), [`mcp_registry.py`](../src/agport/mcp_registry.py) |
| Change tool logs, token usage, context, compaction or spending limits | [Events and budgets](events_and_budgets.md) | [`TurnJournal`](../src/agport/journal.py), [`Meter`](../src/agport/budgets.py) |
| Fix a missing session, unexpected status, search result or dashboard | [Observability](observability.md) | [`overview.py`](../src/agport/overview.py), [`search.py`](../src/agport/search.py) |
| Start a checkout, add an option, reproduce a bug, test or package changes | [Development](development.md) | [`pyproject.toml`](../pyproject.toml), [`PortTestCase`](../tests/test_port.py) |

## Three distinctions to keep in mind

1. **Identity.** A managed session has a stable AGP ID and optionally a name. The provider owns a separate native ID. The worker PID can change between turns.
2. **Ownership.** AGP controls managed sessions. A provider-prefixed reference can address an external session whose original client still owns the process. Resolve ownership before trying a write.
3. **Scope.** The operator can see the port. A managed agent can supervise its descendants. Use a disposable `AGP_HOME` for manual testing. A normal client can start or upgrade a daemon and touch its journal.

Run commands from the repository root with the checkout's Python environment. The distribution and imports use `agport`. The console command is `agp`.
