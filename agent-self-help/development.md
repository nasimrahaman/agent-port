# Development and verification

[Guide index](llms.md) · [Architecture](architecture.md) · [Feature matrix](feature_matrix.md)

Start here to reproduce a bug safely or follow a new option across the codebase. Work at the repository root in an activated virtual environment on POSIX with Python 3.10+ and Git. The default tests use local fixtures.

## Check the checkout and run tests

```sh
python -m pip install -e .
python -c 'import agport; print(agport.__file__)'
python -m unittest discover -s tests -p 'test_steering.py' -v
PYTHONPATH=tests python -m unittest -v test_port.Integration.test_wait_pins_turn
python -m unittest discover -s tests -v
```

- [`PortTestCase`](../tests/test_port.py) creates temporary AGP and provider homes, patches `PATH` to run [Codex and Claude fixtures](../tests/provider_fixture.py) or [Antigravity fixtures](../tests/agy_fixture.py), clears credential overrides and stops its daemon on cleanup. Extend a fixture to reproduce messages, timings or failure paths across a process boundary.
- [`NativeCase`](../tests/test_native.py) sets up native transcript and registration tests. A fresh `AGP_HOME` alone still points native discovery at the user's provider homes.
- [`live_delegation.py`](../tests/live_delegation.py) is an opt-in Codex → Claude → Codex test. `AGP_LIVE_TESTS=1 python tests/live_delegation.py -v` uses real signed-in CLIs and consumes quota. The regular discovery command skips it.

## Offline smoke test

Run this from an unscoped operator shell. The subshell keeps the temporary port separate and prints its path for [read-only inspection](storage.md). `python -m agport` uses the same interpreter as the checkout. The echo provider requires no external CLI.

```sh
(
  set -e
  test -z "$AGP_PARENT"
  AGP_HOME=$(mktemp -d)
  export AGP_HOME
  printf 'Private port at %s\n' "$AGP_HOME"
  trap 'python -m agport stop' EXIT
  python -m agport new echo -n smoke -p first --wait
  python -m agport send smoke second --wait
  python -m agport wait smoke --turn 1 --json
  python -m agport logs smoke --detail full --json
  python -m agport overview --managed --json
)
```

Expect `first`, then `second`, with the explicit wait still returning turn 1. The trap stops only the disposable daemon. The directory remains for inspection. Starting a fresh port also avoids reusing an existing daemon with older in-memory code.

## Carry a change through the system

| Change | Check |
| --- | --- |
| New operation or delivery guarantee | [CLI parser and execution](../src/agport/cli.py), [Client and Session](../src/agport/client.py), [MCP catalog and invocation](../src/agport/mcp.py), [Port.dispatch](../src/agport/daemon.py). A new operation name can prevent an older daemon silently ignoring a new constraint. |
| Session setting | [Capabilities](../src/agport/common.py), [validation](../src/agport/options.py), [creation and adoption](managed_sessions.md), [persistence and migration](storage.md). Test allowed and rejected cases, scoped callers and resume. |
| Native or backend behavior | [Adding a provider](adding_a_provider.md), [permissions and endpoints](permissions_and_endpoints.md), [worker lifecycle](providers.md) and [external ownership](native_sessions.md). Validate both CLI construction and parsed responses. |
| Response field | [Event mapping](events_and_budgets.md), [status and search](observability.md), CLI text and JSON, SDK and MCP. Check old rows with a missing field and size bounds. |
| User-visible behavior | [README](../README.md), [shipped skill](../src/agport/skills/agent-port/SKILL.md), its [references](../src/agport/skills/agent-port/references/), [prime](../src/agport/prime.py), [examples](../examples/supervise.py) and the [matrix](feature_matrix.md). |

## Packaging

[`pyproject.toml`](../pyproject.toml) defines the `agp` script, runtime dependencies and wheel assets. The version comes from [`agport.__version__`](../src/agport/__init__.py). Check [MANIFEST.in](../MANIFEST.in) for source-distribution extras. Test bundled HTML, skill files and `agp prime` from an installed wheel when changing package data.

[`release.yml`](../.github/workflows/release.yml) builds, checks the tag against the wheel, installs it, runs prime and the test suite, then publishes through the `pypi` environment. A matching `v*` or `agport-v*` tag push or a manual dispatch from `main` for an existing tag initiates this workflow. Use local tests for routine verification.
