# Working on agent-port

Start with the [maintenance index](agent-self-help/llms.md). Pick the guide for your change and follow its links to source and tests. The [feature matrix](agent-self-help/feature_matrix.md) compares Codex, Claude Code, Antigravity and the offline echo provider.

For operating sessions, use [the bundled skill](src/agport/skills/agent-port/SKILL.md) or `agp prime`. Those are shipped to agents using AGP. The maintenance guides live in this checkout.

## First checks

- The repository is `agent-port`. The distribution and [Python package](src/agport/__init__.py) are `agport`. Both `agp` and [`python -m agport`](src/agport/__main__.py) call [`agport.cli.main`](src/agport/cli.py).
- Use a project virtual environment. From the repository root, `python -m pip install -e .` installs the checkout. Run `python -c 'import agport; print(agport.__file__)'` to catch a different install on the path.
- The CLI, Python client and MCP tools share [`Client`](src/agport/client.py). The [daemon](src/agport/daemon.py) validates and owns managed sessions. A running daemon can have different code, credentials and `PATH` from your shell.
- The offline suite uses temporary homes and executable provider fixtures. Run `python -m unittest discover -s tests -v` or narrow it with `-p 'test_steering.py'`. See the [development guide](agent-self-help/development.md) for targeted workflows.
- For manual experiments use a fresh, private `AGP_HOME`. Stopping a shared daemon interrupts other sessions. Native discovery also reads provider homes. Use the fixtures for isolated discovery tests.

If you change behavior, follow it across the relevant entry points, tests and shipped documentation. Keep the corresponding maintenance note and matrix in sync. `AGENTS.md` and `CLAUDE.md` link to this file.
