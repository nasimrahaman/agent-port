"""Opt-in local checks. Never return or log a provider's raw output."""

import asyncio
import json
import os
import re
import signal
from contextlib import suppress

from .adapters import ADAPTERS
from .common import PortError, capabilities
from .endpoints import Endpoints

TIMEOUT = 5
MAX_OUTPUT = 16384
STATUS_ARGS = {name: adapter.status_args for name, adapter in ADAPTERS.items()}
VERSION = re.compile(
    r"(?:codex(?:-cli)? |claude(?: code)? |agy |antigravity(?: cli)? )?v?"
    r"([0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}(?:-(?:alpha|beta|rc)[.0-9]*)?)"
    r"(?: \(Claude Code\))?",
    re.IGNORECASE,
)


async def _read(proc):
    data = bytearray()
    while chunk := await proc.stdout.read(4096):
        data.extend(chunk)
        if len(data) > MAX_OUTPUT:
            raise ValueError("Oversized provider response")
    return await proc.wait(), data.decode("utf-8")


async def _probe(provider, *args, env):
    """Return (exit code, output), (None, "") on failure, or None on timeout."""
    # Codex writes login status to stderr. Keep warnings separate from Claude JSON.
    try:
        proc = await asyncio.create_subprocess_exec(
            ADAPTERS[provider].binary,
            *args,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if provider == "codex" else asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return None, ""
    try:
        return await asyncio.wait_for(_read(proc), TIMEOUT)
    except (asyncio.TimeoutError, asyncio.CancelledError, OSError, ValueError) as exc:
        # A wrapper may already have exited while its child holds the pipe.
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)
        with suppress(asyncio.TimeoutError, OSError):
            await asyncio.wait_for(proc.communicate(), 0.5)
        if isinstance(exc, asyncio.CancelledError):
            raise
        return None if isinstance(exc, asyncio.TimeoutError) else (None, "")


def _version(code, output):
    if code == 0:
        for line in output.splitlines():
            match = VERSION.fullmatch(line.strip())
            if match:
                return match[1]
    return None


def _authenticated(provider, code, output):
    if provider == "agy":
        return code == 0 if code in (0, 1) else None
    if provider == "claude":
        try:
            data = json.loads(output)
        except (ValueError, RecursionError):
            return None
        flag = data.get("loggedIn") if isinstance(data, dict) else None
    else:
        lines = [line.strip().lower() for line in output.splitlines()]
        if "not logged in" in lines:
            return False
        flag = any(re.fullmatch(r"logged in(?: (?:using|with) .+)?", line) for line in lines)
        if not flag:
            return None
    if flag is False or (flag is True and code == 0):
        return flag
    return None


async def _check(provider, info, endpoints, config):
    version = authenticated = reason = None
    info.update(auth_mode="unknown", endpoint=None)
    if not info["installed"]:
        reason = "missing_cli"
    elif provider != "echo":
        if config is None:
            info.update(version=None, authenticated=None, ready=False, reason="invalid_endpoint")
            return
        try:
            endpoint = endpoints.for_session({"provider": provider}, config)
        except PortError:
            info.update(version=None, authenticated=None, ready=False, reason="invalid_endpoint")
            return
        info.update(auth_mode=endpoint.auth_mode, endpoint=endpoint.hostname)
        version_probe = _probe(provider, "--version", env=endpoints.environment())
        if endpoint.auth_mode == "api_key":
            # Check presence locally. Do not send the key to a probe or claim it was verified.
            version_result = await version_probe
            auth_result = None
        else:
            version_result, auth_result = await asyncio.gather(
                version_probe, _probe(provider, *STATUS_ARGS[provider], env=endpoint.env)
            )
        if version_result is not None:
            version = _version(*version_result)
        if auth_result is not None:
            authenticated = _authenticated(provider, *auth_result)
        if endpoint.missing:
            reason = "missing_api_key"
        elif authenticated is False:
            reason = "signed_out"
        elif version_result is None or (auth_result is None and endpoint.auth_mode != "api_key"):
            reason = "timeout"
        elif authenticated is None and endpoint.auth_mode != "api_key":
            reason = "auth_unknown"
        elif version is None:
            reason = "version_unknown"
    info.update(version=version, authenticated=authenticated, ready=reason is None, reason=reason)


async def check_providers(endpoints=None):
    endpoints = endpoints or Endpoints()
    try:
        config = endpoints.read()
    except PortError:
        config = None
    rows = capabilities()
    await asyncio.gather(
        *(_check(provider, info, endpoints, config) for provider, info in rows.items())
    )
    return rows
