"""Execute a single provider turn in the calling process, without a managed session."""

import asyncio
import json
import os
import re
import time
from pathlib import Path
from urllib.parse import quote

from . import budgets, journal, permissions, providers
from .accounting import Accounting
from .client import resolve_paths
from .common import (
    DEFAULT_PERMISSION_MODE,
    PortError,
    ProviderInterrupted,
    can_disable_history,
    select_backend,
)
from .config import VARIABLE
from .endpoints import KEYS, Endpoint, Endpoints
from .event_mapping import ProviderEvents
from .options import check_model, check_prompt, validate_answer, validate_options

SENSITIVE = re.compile(
    r"(?:^|_)(?:KEY|TOKEN|PASSWORD|SECRET|APIKEY|CREDENTIALS?|AUTH|COOKIE|HEADERS?)(?:_|$)",
    re.IGNORECASE,
)
MANAGED_ONLY = {"max_session_tokens", "max_session_cost_usd", "max_children", "allow_endpoints"}


def _environment(provider, env, pass_env, secret_env):
    source = os.environ.copy()
    if env is not None:
        for name, value in env.items():
            if not VARIABLE.fullmatch(name) or name.startswith("AGP_"):
                raise PortError("Expected an environment variable name outside AGP_*")
            if value is None:
                source.pop(name, None)
            elif isinstance(value, str) and "\0" not in value:
                source[name] = value
            else:
                raise PortError("Environment values must be strings or None to unset")
    for names in (pass_env, secret_env):
        if not isinstance(names, (list, tuple)) or not all(
            isinstance(k, str)
            and VARIABLE.fullmatch(k)
            and k in source
            and not k.startswith("AGP_")
            for k in names
        ):
            raise PortError("Expected names of existing non-AGP environment variables")
    if any(name not in KEYS.values() or name == KEYS.get(provider) for name in pass_env):
        raise PortError("pass_env accepts only a different provider's API key variable name")
    return source


def _secrets(source, names):
    values = {v for k, v in source.items() if v and (k in names or SENSITIVE.search(k))}
    return (
        values
        | {quote(v, safe="") for v in values}
        | {json.dumps(v, ensure_ascii=False)[1:-1] for v in values}
    )


async def _prepare(
    provider,
    prompt,
    backend,
    cwd,
    model,
    resume,
    continue_session,
    persist_session,
    options,
    source,
    passthrough,
):
    if os.getenv("AGP_PARENT"):
        raise PortError("Foreground execution is operator-only. Delegate with a managed child.")
    backend = select_backend(provider, backend)
    if backend == "pty":
        raise PortError("Use agp new for an interactive PTY")
    check_model(model)
    check_prompt(prompt, backend, provider)
    if type(continue_session) is not bool or type(persist_session) is not bool:
        raise PortError("Expected boolean session controls")
    if resume is not None:
        if not isinstance(resume, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", resume
        ):
            raise PortError("Pass the native session ID returned by run")
        if continue_session:
            raise PortError("Choose either resume or continue_session")
    if not persist_session:
        if not can_disable_history(provider, backend):
            raise PortError(f"{provider}/{backend} does not support disabling session persistence")
        if provider == "codex" and (resume or continue_session):
            raise PortError("Codex ephemeral turns require a new thread")
    if provider == "echo" and (model or resume or continue_session):
        raise PortError("echo has no model or native session")
    options = {k: v for k, v in options.items() if v is not None}
    if MANAGED_ONLY.intersection(options):
        raise PortError("Child grants and shared budgets require a managed session")
    if options.pop("no_agp_tools", True) is not True:
        raise PortError("AGP tools require a managed session")
    if provider != "echo":
        options["no_agp_tools"] = True
        options.setdefault("permission_mode", DEFAULT_PERMISSION_MODE)
    args = {"cwd": cwd, "options": options}
    resolve_paths("new", args, None)
    if not Path(args["cwd"]).is_dir():
        raise PortError("Specify an existing working directory")
    options = await validate_options(provider, backend, None, 0, args["options"])
    if provider != "echo":
        endpoints = Endpoints(environ=source)
        endpoints.validate(provider, options, None)
    session = dict(
        options,
        id=None,
        provider=provider,
        backend=backend,
        cwd=args["cwd"],
        model=model,
        native_id=resume,
        continue_session=continue_session,
        ephemeral=not persist_session,
    )
    if provider == "echo":
        return session, Endpoint({}, [], (), None, "offline")
    endpoint = endpoints.for_session(session)
    endpoint.require_key()
    # Other providers' API keys may be inputs to programs the agent runs.
    # Require explicit consent and never override the selected provider's auth.
    for name in passthrough:
        if name in KEYS.values() and name != KEYS[provider] and name in source:
            endpoint.env[name] = source[name]
    return session, endpoint


class RunStream:
    """The provider emit interface with a live consumer instead of a SQLite journal."""

    def __init__(self, provider, on_event):
        self.provider = provider
        self.endpoint = Endpoint({}, [], (), None, "offline")
        self.on_event = on_event
        self.seq = 0
        self.native_id = None
        self.permission = {}
        self.usage = {}

    def start(self, session, endpoint):
        self.endpoint = endpoint
        self.native_id = session["native_id"]
        mode = session.get("permission_mode")
        if mode:
            self.permission["permission_mode"] = mode
            if mode in permissions.TRACKED:
                self.permission["effective_permission_mode"] = "unknown"
        self.meter = budgets.Meter(None, session, 1) if budgets.enabled(session) else None
        self.accounting = Accounting(session, {}, self.detail, self.meter)
        self.events = ProviderEvents(self.detail, self.accounting, endpoint.secrets)
        self.publish("start", provider=self.provider, backend=session["backend"])

    def publish(self, kind, **fields):
        self.seq += 1
        event = {
            "type": kind,
            "kind": kind,
            "seq": self.seq,
            "at": time.time(),
            "version": 1,
            **fields,
        }
        if self.on_event:
            self.on_event(event)
        return event

    def detail(self, kind, data, raw=None):
        if self.on_event:
            self.publish(kind, data=journal.clean(data, self.endpoint.redact))

    def result(self, status, code, text, *, structured=False):
        text = self.endpoint.redact(text)
        if code:
            text = text[:4096]
        fields = {"structured_output": json.loads(text)} if structured else {}
        return self.publish(
            "result",
            provider=self.provider,
            native_id=self.endpoint.redact(self.native_id) if self.native_id else None,
            status=status,
            exit_code=code,
            is_error=bool(code),
            error=text if code else None,
            result=text,
            usage=journal.clean(self.usage, self.endpoint.redact),
            **self.permission,
            **fields,
        )

    def __call__(self, kind, value, *, parent=None):
        if kind in ("tool", "tool_output"):
            return  # The structured mapper already delivered this call or result.
        if kind == "native":
            if self.native_id and self.native_id != value:
                raise PortError("Provider returned a different session ID on resume")
            self.native_id = value
        elif kind == "permission":
            if not value or self.permission == value:
                return
            self.permission.update(value)
            self.detail(kind, value)
            return
        elif kind == "usage":
            self.usage = json.loads(value)
            if self.meter:
                self.meter.observe(self.usage)
            return
        elif kind == "context":
            self.detail(kind, value)
            return
        elif kind == "init":
            self.detail(kind, json.loads(value))
            return
        text = self.endpoint.redact(value)
        data = {"text": text}
        if kind == "message":
            data["role"] = "assistant"
        if parent:
            data["parent_call_id"] = self.endpoint.redact(str(parent))
        self.publish(kind, text=text, data=data)

    def finish(self):
        self.events.finish()
        usage = self.usage or self.accounting.finish()
        self.usage = {k: v for k, v in usage.items() if k != "cumulative"}
        if (
            self.provider in ("claude", "codex")
            and {"input_tokens", "output_tokens"} <= usage.keys()
        ):
            self.usage.setdefault("total_tokens", budgets.token_count(self.provider, usage))
        if self.usage:
            self.detail("usage", {"scope": "turn", **self.usage})

    def verify(self):
        if self.meter:
            # Claude enforces --max-budget-usd itself. On resume its cumulative
            # cost is evidence of reporting, but cannot be billed as this turn.
            reported = self.accounting.resumed and "cost_usd" in self.accounting.cumulative
            self.meter.verify(native_cost_reported=reported)


async def _execute(session, prompt, stream):
    if session["provider"] == "echo":
        stream("message", prompt)
        return prompt
    if stream.meter:
        limit = stream.meter.available().get("cost_usd")
        if limit is not None:
            session["turn_budget_usd"] = format(limit, "f")
    worker = providers.Worker(stream.endpoint)
    try:
        try:
            answer = await worker.run(session, prompt, stream)
        finally:
            stream.finish()
        stream.verify()
        if not isinstance(answer, str) or len(answer) > 500000:
            raise PortError("Invalid or oversized provider answer")
        if schema := session.get("output_schema"):
            await asyncio.to_thread(validate_answer, schema, stream.endpoint.redact(answer))
        return answer
    finally:
        await worker.close()


async def arun(
    provider,
    prompt,
    *,
    backend=None,
    cwd=None,
    model=None,
    resume=None,
    continue_session=False,
    persist_session=True,
    env=None,
    pass_env=(),
    secret_env=(),
    on_event=None,
    **options,
):
    """Run one turn. Return the terminal result dict, including on provider failure.

    The optional synchronous on_event callback receives progress and the terminal
    result. env overlays the invocation environment without modifying os.environ.
    Cancelling the coroutine stops the worker and propagates CancelledError.
    """
    stream = RunStream(provider, on_event)
    try:
        source = _environment(provider, env, pass_env, secret_env)
        secrets = _secrets(source, secret_env)
        stream.endpoint.secrets = tuple(sorted(secrets, key=len, reverse=True))
        session, endpoint = await _prepare(
            provider,
            prompt,
            backend,
            cwd,
            model,
            resume,
            continue_session,
            persist_session,
            options,
            source,
            set(pass_env).union(env or ()),
        )
        endpoint.secrets = tuple(sorted(secrets.union(endpoint.secrets), key=len, reverse=True))
        stream.start(session, endpoint)
        answer = await asyncio.wait_for(
            _execute(session, prompt, stream), session.get("max_runtime")
        )
    except asyncio.CancelledError:
        stream.result("interrupted", 130, "Run interrupted")
        raise
    except asyncio.TimeoutError:
        return stream.result("interrupted", 124, "Run timed out")
    except ProviderInterrupted as exc:
        return stream.result("interrupted", 130, str(exc))
    except Exception as exc:  # noqa: BLE001 - malformed provider replies still need a redacted result
        return stream.result("failed", 1, str(exc) or type(exc).__name__)
    return stream.result("completed", 0, answer, structured=bool(session.get("output_schema")))


async def foreground_loop(coro):
    """Keep asyncio responsive through child and thread shutdown in restricted sandboxes."""
    loop = asyncio.get_running_loop()

    def tick():
        # Some sandboxes disable the event loop's socketpair wakeup. This
        # private loop closes after asyncio.run shuts down its executor.
        loop.call_later(0.25, tick)

    tick()
    return await coro


def run(provider, prompt, **options):
    """Synchronous counterpart to arun. In an event loop use await arun(...)."""
    return asyncio.run(foreground_loop(arun(provider, prompt, **options)))
