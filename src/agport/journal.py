"""Bounded structured detail alongside the existing summary journal."""

import json
import os
import re
from dataclasses import dataclass

from .accounting import Accounting
from .event_mapping import ProviderEvents

# Credentials managed by AGP are redacted by Endpoint.redact. Also avoid
# persisting common credential fields in tool payloads and debug records.
PRIVATE = re.compile(
    r"(?i)(?:^|[_-])(?:authorization|token|password|secret|api[_-]?key|cookie|headers?|env)$"
    r"|^(?:accessToken|refreshToken|clientSecret|privateKey|thinking|reasoning|signature|encrypted_content)$"
)
BEARER = re.compile(r"(?i)\bBearer\s+[^\s,;\"']+")


def clean(value, redact, depth=0):
    if depth > 24:
        return "[depth limit]"
    if isinstance(value, dict):
        return {
            redact(key): "[redacted]" if PRIVATE.search(key) else clean(item, redact, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [clean(v, redact, depth + 1) for v in value]
    if isinstance(value, str):
        return BEARER.sub("Bearer [redacted]", redact(value))
    return value


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


TURN_LIMIT = encode({"version": 1, "truncated": True, "reason": "turn_limit"})


@dataclass(frozen=True)
class Limits:
    event: int = 64 * 1024
    turn: int = 1024 * 1024
    raw: bool = False

    @classmethod
    def from_env(cls):
        def limit(key, default, maximum):
            value = int(os.getenv(key, default))
            if key == "AGP_TURN_EVENT_BYTES" and value == 0:
                return value
            if not 512 <= value <= maximum:
                raise ValueError(f"{key} must be between 512 and {maximum}")
            return value

        return cls(
            limit("AGP_EVENT_BYTES", cls.event, 512 * 1024),
            limit("AGP_TURN_EVENT_BYTES", cls.turn, 64 * 1024 * 1024),
            os.getenv("AGP_RAW_EVENTS") == "1",
        )


def bounded(data, limit):
    """Drop raw first, then shorten large fields while preserving IDs and types."""
    text = encode(data)
    if len(text.encode()) <= limit:
        return text
    data = {**data, "truncated": True}
    data.pop("raw", None)
    if len(encode(data).encode()) <= limit:
        return encode(data)
    for key in ("output", "input", "diff", "items", "error", "path", "name"):
        if key not in data:
            continue
        value = data.pop(key)
        preview = value if isinstance(value, str) else encode(value)
        room = limit - len(encode(data).encode()) - len(key) - 24
        if room > 0:
            # JSON punctuation and control characters can expand when encoded.
            preview = preview.encode()[:room].decode(errors="ignore")
            while preview and len(encode(preview).encode()) > room:
                preview = preview[: len(preview) // 2]
            data[key] = preview
            return encode(data)
    return encode({"version": 1, "truncated": True})


class TurnJournal:
    """Provider adapters emit legacy signals and normalized detail on the same timeline."""

    def __init__(self, store, session, number, endpoint, limits, emit, notify, meter=None):
        self.store = store
        self.sid = session["id"]
        self.number = number
        self.endpoint = endpoint
        self.limits = limits
        self.emit = emit
        self.notify = notify
        self.remaining = limits.turn
        baseline = (
            store.usage_totals(self.sid, turn=number - 1)
            if session.get("native_id") and session["provider"] != "agy"
            else {}
        )
        self.meter = meter
        self.aggregate_recorded = False
        self.accounting = Accounting(session, baseline, self.detail, meter)
        self.events = ProviderEvents(self.detail, self.accounting, endpoint.secrets)

    def __call__(self, kind, value, *, parent=None):
        if parent and self.limits.turn:
            self.emit(
                kind,
                value,
                data=encode({"parent_call_id": self.endpoint.redact(str(parent))[:256]}),
            )
        elif kind == "usage" and self.accounting.model:
            self.emit(
                kind,
                value,
                data=encode({"model": self.endpoint.redact(str(self.accounting.model))[:256]}),
            )
        else:
            self.emit(kind, value)
        if kind == "usage":
            # Antigravity emits its authoritative aggregate through this path.
            self.aggregate_recorded = True
            if self.meter:
                self.meter.observe(json.loads(value))

    def detail(self, kind, data, raw=None):
        if not self.remaining:
            return
        if self.limits.raw and raw is not None:
            data = {**data, "raw": raw}
        try:
            payload = bounded(
                {"version": 1, **clean(data, self.endpoint.redact)}, self.limits.event
            )
        except (ValueError, RecursionError):
            payload = encode({"version": 1, "truncated": True, "reason": "invalid_payload"})
        size = len(payload.encode())
        # Reserve enough space for one terminal marker, even with tiny caps.
        if size + len(TURN_LIMIT) > self.remaining:
            kind = "truncated"
            payload = TURN_LIMIT
            self.remaining = 0
        else:
            self.remaining -= size
        self.store.emit(self.sid, self.number, kind, "", data=payload, visibility="full")
        self.notify()

    def finish(self):
        self.events.finish()
        if self.aggregate_recorded:
            return
        usage = self.accounting.finish()
        if self.meter and not usage and self.meter.failure:
            usage = {"partial": True}
        if usage:
            if model := usage.get("model"):
                usage["model"] = self.endpoint.redact(str(model))[:256]
            self.store.emit(self.sid, self.number, "usage", encode(usage), visibility="full")
            self.notify()
