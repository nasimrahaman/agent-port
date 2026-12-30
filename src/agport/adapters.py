"""Managed provider contracts. Keep discovery and capability queries offline."""

from dataclasses import dataclass

BACKENDS = ("exec", "protocol", "pty")


@dataclass(frozen=True)
class Adapter:
    binary: str
    default: str
    efforts: tuple[str, ...]
    status_args: tuple[str, ...]
    api_key: str
    base_url: str
    workspace_policy: str
    allowed_tools_effect: str | None = None
    backends: tuple[str, ...] = BACKENDS
    options: tuple[str, ...] = ()
    permission_modes: tuple[str, ...] = ("default", "auto", "workspace", "bypass")
    compact: bool = True
    launch_effort: bool = True

    def command(self, session, spec, server, hint, effort, schema_path, prompt):
        raise NotImplementedError

    async def turn(self, worker, session, prompt, emit):
        raise NotImplementedError

    def observe_stderr(self, worker, data):
        """Observe bounded chunks before earlier diagnostics are dropped."""


class Claude(Adapter):
    def command(self, session, spec, server, hint, effort, schema_path, prompt):
        from .providers import claude_command

        return claude_command(session, spec, server, hint, effort)

    async def turn(self, worker, session, prompt, emit):
        from .providers import claude

        return await claude(
            worker.proc,
            prompt,
            emit,
            session["backend"] == "protocol",
            structured=bool(session.get("output_schema")),
            compact=session.get("operation") == "compact",
            channel=worker.steering,
            permission_mode=session.get("permission_mode"),
        )


class Codex(Adapter):
    def command(self, session, spec, server, hint, effort, schema_path, prompt):
        from .providers import codex_command

        return codex_command(session, spec, server, effort, schema_path)

    async def turn(self, worker, session, prompt, emit):
        from .providers import codex_exec

        if worker.codex:
            return await worker.codex.run(session, prompt, emit, worker.steering)
        return await codex_exec(worker.proc, prompt, emit, session.get("permission_mode"))


class Antigravity(Adapter):
    def observe_stderr(self, worker, data):
        from .agy import DENIAL
        from .permissions import agy_fallback

        if DENIAL.search(data.decode(errors="replace")):
            worker.permission_denied = True
        if not worker.permission:
            worker.permission = agy_fallback(data)

    def command(self, session, spec, server, hint, effort, schema_path, prompt):
        from .agy import command

        return command(session, spec, server, hint, effort, prompt)

    async def turn(self, worker, session, prompt, emit):
        from .agy import turn

        try:
            return await turn(worker, session, prompt, emit)
        finally:
            # stderr may arrive after init or be the only signal on failure.
            emit("permission", worker.permission)


ADAPTERS = {
    "codex": Codex(
        "codex",
        "protocol",
        ("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"),
        ("login", "status"),
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        workspace_policy="workspace-write",
        launch_effort=False,
    ),
    "claude": Claude(
        "claude",
        "exec",
        ("low", "medium", "high", "xhigh", "max"),
        ("auth", "status", "--json"),
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        workspace_policy="accept-edits",
        allowed_tools_effect="select_and_approve",
        options=(
            "strict_mcp",
            "builtin_tools",
            "approved_tools",
            "allowed_tools",
            "disallowed_tools",
        ),
    ),
    "agy": Antigravity(
        "agy",
        "protocol",
        ("none", "low", "medium", "high", "xhigh", "max"),
        ("login", "--status"),
        "GEMINI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        workspace_policy="accept-edits",
        allowed_tools_effect="approve",
        compact=False,
        permission_modes=("default", "workspace", "accept-edits", "auto", "plan", "bypass"),
        options=(
            "sandbox",
            "approved_tools",
            "allowed_tools",
            "disallowed_tools",
            "tool_permission",
            "mcp_config",
        ),
    ),
}
