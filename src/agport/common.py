"""Wire conventions and private local paths shared by daemon and clients."""

import json
import os
import shutil
from pathlib import Path

from . import adapters
from .adapters import ADAPTERS

PROVIDERS = (*ADAPTERS, "echo")
BACKENDS = adapters.BACKENDS
DEFAULT_BACKENDS = {name: adapter.default for name, adapter in ADAPTERS.items()} | {"echo": "exec"}
DEFAULT_PERMISSION_MODE = "auto"
EFFORTS = {name: adapter.efforts for name, adapter in ADAPTERS.items()}
MAX_FRAME = 16 * 1024 * 1024
LONG_POLL = 15
REPORT_STATES = ("working", "blocked", "needs-input", "done")
BUDGET_KEYS = ("max_tokens", "max_cost_usd", "max_session_tokens", "max_session_cost_usd")
OVERVIEW_BYTES = 8192


class PortError(Exception):
    """An operation rejected by agent-port."""


class ProviderInterrupted(PortError):
    """A provider reported that the turn was cancelled."""


def backends(provider):
    return ADAPTERS[provider].backends if provider in ADAPTERS else ("exec",)


def can_steer(provider, backend):
    return (backend == "pty" and provider in ADAPTERS) or (
        backend == "protocol" and provider in ("codex", "claude")
    )


def can_disable_history(provider, backend):
    return backend != "pty" and (
        provider in ("codex", "echo") or (provider == "claude" and backend == "exec")
    )


def select_backend(provider, backend=None):
    if provider not in PROVIDERS:
        raise PortError(f"Unknown provider. Choose from {', '.join(PROVIDERS)}")
    if backend is None:
        return DEFAULT_BACKENDS[provider]
    if backend not in backends(provider):
        raise PortError(f"Unsupported backend {backend!r} for {provider}")
    return backend


def budget_enforcement(provider, backend):
    if backend == "pty" or provider == "echo":
        return {}
    if provider == "claude":
        return {"tokens": "model_estimate", "cost_usd": "native"}
    if provider == "codex" and backend == "exec":
        return {"tokens": "turn_end"}
    return {"tokens": "model"}


def session_options(provider, backend):
    options = ["max_runtime", "max_children"]
    if provider in EFFORTS:
        options.extend(
            [
                "effort",
                "permission_mode",
                "no_agp_tools",
                "instructions",
                "skills",
                "skill_mode",
                "mcp",
                "allowed_mcp_tools",
                "denied_mcp_tools",
                "add_dirs",
                "endpoint",
                "base_url",
                "api_key_env",
                "api_key_file",
                "allow_endpoints",
            ]
        )
        options.extend(ADAPTERS[provider].options)
        if backend != "pty":
            options.append("output_schema")
            options.extend(("max_tokens", "max_session_tokens"))
            if provider == "claude":
                options.extend(("max_cost_usd", "max_session_cost_usd"))
    return options


def capabilities():
    return {
        provider: {
            "default": DEFAULT_BACKENDS[provider],
            "installed": provider == "echo" or shutil.which(ADAPTERS[provider].binary) is not None,
            "backends": {
                backend: {
                    "persistent": backend != "exec",
                    "interactive": backend == "pty",
                    "structured_events": backend != "pty",
                    "foreground": backend != "pty",
                    "ephemeral": can_disable_history(provider, backend),
                    "resume": provider != "echo",
                    "continue_session": backend != "pty" and provider in ADAPTERS,
                    "steer": can_steer(provider, backend),
                    "queue": provider in ADAPTERS,
                    "session_options": session_options(provider, backend),
                    "allowed_tools_effect": ADAPTERS[provider].allowed_tools_effect
                    if provider in ADAPTERS
                    else None,
                    "workspace_policy": ADAPTERS[provider].workspace_policy
                    if provider in ADAPTERS
                    else None,
                    "budget_enforcement": budget_enforcement(provider, backend),
                    "permission_modes": list(ADAPTERS[provider].permission_modes)
                    if provider in ADAPTERS
                    else [],
                    "default_permission_mode": DEFAULT_PERMISSION_MODE
                    if provider in ADAPTERS
                    else None,
                    "effort_levels": list(EFFORTS.get(provider, ())),
                    "turn_effort": provider in EFFORTS and backend != "pty",
                    "context": provider != "echo",
                    "compact": provider in ADAPTERS
                    and ADAPTERS[provider].compact
                    and backend != "pty",
                    "compact_instructions": provider == "claude" and backend != "pty",
                }
                for backend in backends(provider)
            },
        }
        for provider in PROVIDERS
    }


class TurnError(PortError):
    """A provider failed or was interrupted. Full turn data is in .turn."""

    def __init__(self, turn):
        self.turn = turn
        super().__init__(turn["error"] or turn["status"])


def home():
    return Path(os.environ.get("AGP_HOME", "~/.agent-port")).expanduser().resolve()


def ensure_home():
    root = home()
    root.mkdir(exist_ok=True, mode=0o700, parents=True)
    st = root.stat()
    if st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise PortError(f"AGP_HOME must be private and owned by you (mode 700): {root}")
    return root


def frame(body, *, default=None):
    data = (json.dumps(body, ensure_ascii=False, allow_nan=False, default=default) + "\n").encode()
    if len(data) > MAX_FRAME:
        raise PortError("Message too large")
    return data
