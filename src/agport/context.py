"""Last observed context occupancy. Never add up session or turn usage."""

import asyncio
import io
import time
from typing import NamedTuple

from . import native, permissions
from .common import PortError

TAIL = 256 * 1024


def count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def snapshot(used, window, source, *, at=None):
    used = count(used)
    window = count(window) or None
    known = used is not None and window is not None
    return {
        "used_tokens": used,
        "window_tokens": window,
        "remaining_tokens": max(0, window - used) if known else None,
        "used_percent": round(100 * used / window, 2) if known else None,
        "estimated": True if used is not None else None,
        "source": source,
        "observed_at": at if at is not None else time.time(),
    }


def report(session, usage):
    if not usage:
        usage = {**snapshot(None, None, None), "observed_at": None}
    return {"session": session, **usage}


def codex(usage, *, at=None):
    if not isinstance(usage, dict):
        return None
    last = usage.get("last", usage.get("last_token_usage"))
    if not isinstance(last, dict):
        return None
    used = count(last.get("totalTokens", last.get("total_tokens")))
    if used is None:
        return None
    window = usage.get("modelContextWindow", usage.get("model_context_window"))
    return snapshot(used, window, "codex_usage", at=at)


def claude(usage, window=None, *, at=None):
    if not isinstance(usage, dict) or count(usage.get("input_tokens")) is None:
        return None
    # Prompt cache reads and writes also occupy the context window. Claude
    # reports output separately. Use the latest main assistant response only.
    keys = (
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
    )
    parts = [count(usage.get(k, 0)) for k in keys]
    if None in parts or not sum(parts):
        return None
    return snapshot(sum(parts), window, "claude_usage", at=at)


def tail(item):
    """Read complete records from a bounded tail, shared with overview."""
    if not item.path:
        return None, False
    try:
        with item.path.open("rb") as stream:
            start = max(0, stream.seek(0, 2) - TAIL)
            stream.seek(max(0, start - 1))
            window = io.BytesIO(stream.read(TAIL + 1))
    except OSError:
        return None, False
    if start:
        window.readline()
    return window, bool(start)


def from_record(item, row):
    kind = row.get("type")
    if item.provider == "codex":
        data = row.get("payload")
        if kind == "compacted":
            return snapshot(None, None, "compaction", at=native.timestamp(item, row))
        if kind == "event_msg" and isinstance(data, dict) and data.get("type") == "token_count":
            return codex(data.get("info"), at=native.timestamp(item, row))
    elif not row.get("isSidechain") and row.get("sessionId", item.native_id) == item.native_id:
        if kind == "system" and row.get("subtype") == "compact_boundary":
            meta = row.get("compactMetadata")
            used = meta.get("postTokens") if isinstance(meta, dict) else None
            return snapshot(used, None, "compaction", at=native.timestamp(item, row))
        message = row.get("message")
        if kind == "assistant" and isinstance(message, dict) and not row.get("isApiErrorMessage"):
            return claude(message.get("usage"), at=native.timestamp(item, row))
    return None


class TurnMetadata(NamedTuple):
    usage: dict | None = None
    permission: dict | None = None
    sandbox_error: str | None = None


def transcript(item, uuid=None):
    return _metadata(item, uuid, None).usage


def _metadata(item, uuid, since, requested="auto"):
    if item.provider == "agy":
        from .agy_native import context_usage

        return TurnMetadata(context_usage(item))
    window, _ = tail(item)
    latest = mode = error = None
    calls = set()
    if window:
        for _, _, row in native.records(window):
            if uuid and row.get("uuid") != uuid:
                continue
            latest = from_record(item, row) or latest
            if since is not None:
                if item.provider == "codex" and requested != "bypass":
                    error = error or permissions.rollout_error(row, since, calls)
                mode = permissions.from_record(item, row, since, mode, requested)
    return TurnMetadata(latest, mode, error)


def lookup(provider, native_id, uuid=None):
    return turn_metadata(provider, native_id, None, uuid=uuid).usage


def turn_metadata(provider, native_id, since, *, uuid=None, requested="auto"):
    """Use the same bounded transcript read for usage and current-turn evidence."""
    if not native_id or not native.UUID.fullmatch(native_id):
        return TurnMetadata()
    try:
        return _metadata(native.resolve(provider + ":" + native_id), uuid, since, requested)
    except (OSError, PortError):
        return TurnMetadata()


async def fill_missing(rows):
    """Include adopted and pre-upgrade sessions without scanning per session."""
    for provider in ("codex", "claude", "agy"):
        missing = {
            r["native_id"]: r
            for r in rows
            if r["provider"] == provider
            and not r["closed"]
            and "context" not in r
            and native.UUID.fullmatch(r["native_id"] or "")
        }
        if missing:
            found = await asyncio.to_thread(_read_missing, provider, set(missing))
            for sid, usage in found.items():
                missing[sid]["context"] = usage


def _read_missing(provider, ids):
    return {
        item.native_id: usage
        for item in native.scan(provider, saved=True, ids=ids)
        if (usage := transcript(item))
    }


def describe(usage):
    if not usage or usage["used_tokens"] is None:
        return "Context usage unavailable"
    used = f"~{usage['used_tokens']:,}"
    if usage["window_tokens"] is None:
        return f"{used} tokens in context (window unknown)"
    return (
        f"{used} / {usage['window_tokens']:,} tokens ({usage['used_percent']:g}% used, "
        f"{usage['remaining_tokens']:,} remaining)"
    )
