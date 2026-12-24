"""Small, evidence-based session summaries for supervisors."""

import asyncio
import json
from collections import Counter
from pathlib import Path

from . import context, native
from .common import OVERVIEW_BYTES, PROVIDERS, REPORT_STATES, PortError

ATTENTION = ("blocked", "needs-input", "failed", "interrupted")
CODEX_EVENTS = {
    "task_started": "running",
    "task_complete": "completed",
    "turn_aborted": "interrupted",
}


def preview(value, limit=160):
    """Bound and flatten untrusted prompts, replies, paths and provider fields."""
    text = "".join(c if c.isprintable() else " " for c in value[:limit])
    return " ".join(text.split()) + ("…" if len(value) > limit else "")


def report(port, parent, state, summary):
    if not parent or parent["status"] != "running":
        raise PortError("Only a running managed agent can report its own progress")
    if state not in REPORT_STATES:
        raise PortError(f"Expected a report state from {', '.join(REPORT_STATES)}")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 500:
        raise PortError("Expected a nonempty progress summary of at most 500 characters")
    text = json.dumps({"state": state, "summary": summary.strip()}, ensure_ascii=False)
    port.record(parent["id"], parent["turn"], "report", text)
    return {"id": parent["id"], "turn": parent["turn"], "state": state}


def managed_summary(store, row):
    sid, number = row["id"], row["turn"]
    result = {
        "id": sid,
        "source": "managed",
        "provider": row["provider"],
        "turn": number,
        "cwd": preview(row["cwd"], 256),
        "updated": row["updated"],
        "status": row["status"],
        "state": row["status"],
        "basis": "turn",
    }
    for field in (
        "name",
        "parent",
        "context",
        "operation",
        "queued",
        "permission_mode",
        "effective_permission_mode",
        "permission_fallback",
    ):
        if row.get(field):
            result[field] = row[field]
    if not number:
        result["basis"] = "session"
        return result

    turn, recent = store.brief(sid, number)
    result["prompt"] = preview(turn["prompt"])
    if recent:
        result["updated"] = max(result["updated"], next(iter(recent.values()))["at"])
    if turn["error"]:
        result["latest"] = {"kind": "error", "text": preview(turn["error"])}
    elif turn["answer"]:
        result["latest"] = {"kind": "answer", "text": preview(turn["answer"])}
    else:
        for kind, event in recent.items():
            if kind in ("message", "tool"):
                result["latest"] = {"kind": kind, "text": preview(event["text"])}
                break
    if row["closed"] is not None:
        result.update(basis="session", turn_status=turn["status"])
        return result
    if "report" in recent:
        event = recent["report"]
        progress = json.loads(event["text"])
        state = progress["state"]
        result["report"] = {
            "state": state,
            "summary": preview(progress["summary"]),
            "at": event["at"],
        }
        # Terminal errors always win. A done report is provisional until the turn ends.
        if (state in ("blocked", "needs-input") and row["status"] in ("running", "completed")) or (
            state == "done" and row["status"] == "completed"
        ):
            result.update(state=state, basis="report")
    if row.get("permission_fallback"):
        result["attention"] = "permission_fallback"
    if "denied" in recent:
        result["denied"] = preview(recent["denied"]["text"], 80)
        result["attention"] = "denied"
    return result


def read_tail(item, result):
    """Look only at complete records in a bounded window, including Codex lifecycle events."""
    if item.provider == "agy":
        try:
            page = native.inspect(item, limit=20)
        except PortError:
            result["history"] = "unavailable"
            return
        if usage := context.transcript(item):
            result["context"] = usage
        for event in page["events"]:
            if event["kind"] == "prompt":
                result["prompt"] = preview(event["text"])
                result.pop("latest", None)
            else:
                result["latest"] = {"kind": event["kind"], "text": preview(event["text"])}
        return
    window, truncated = context.tail(item)
    if window is None:
        result["history"] = "unavailable"
        return
    if truncated:
        result["history"] = "tail"
    signal = None
    for _, _, row in native.records(window):
        if usage := context.from_record(item, row):
            result["context"] = usage
        if item.provider == "codex" and row.get("type") == "event_msg":
            payload = row.get("payload")
            kind = payload.get("type") if isinstance(payload, dict) else None
            if isinstance(kind, str) and kind in CODEX_EVENTS:
                signal = kind
                if kind == "task_started":
                    result.pop("prompt", None)
                    result.pop("latest", None)
        message = native.message(item, row)
        if not message:
            continue
        kind, text = message
        if kind == "prompt":
            result["prompt"] = preview(text)
            result.pop("latest", None)
            if signal != "task_started":
                signal = None
        else:
            result["latest"] = {"kind": kind, "text": preview(text)}
    if signal and item.status == "open":
        result.update(state=CODEX_EVENTS[signal], basis="transcript", signal=signal)


def native_summary(item):
    result = {
        "id": item.ref,
        "source": "native",
        "provider": item.provider,
        "cwd": preview(item.cwd, 256),
        "updated": item.updated,
        "status": item.status,
        "state": item.status,
        "basis": "registration",
    }
    if isinstance(item.state, str):
        result["provider_state"] = preview(item.state, 40)
        states = {"busy": "running", "idle": "idle", "waiting_for_input": "needs-input"}
        if item.status == "open" and item.state in states:
            result.update(state=states[item.state], basis="provider")
    read_tail(item, result)
    return result


def page(rows, offset, limit, max_bytes):
    def size(value):
        return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))

    def priority(row):
        group = 0 if "attention" in row else 1 if row["state"] == "running" else 2
        return group, row["state"] == "closed", -row["updated"], row["id"]

    rows.sort(key=priority)
    result = {
        "total": len(rows),
        "attention": sum("attention" in r for r in rows),
        "counts": dict(Counter(r["state"] for r in rows)),
        "sessions": [],
        "next_offset": None,
    }
    # Reserve room for a continuation offset, the trailing newline and list separators.
    remaining = max_bytes - size(result) - len(str(len(rows))) - 1
    for row in rows[offset : offset + limit]:
        if size(row) + 2 > remaining:
            if result["sessions"]:
                break
            # Even a tiny page can advance past a row full of multibyte text.
            row = {
                k: v
                for k, v in row.items()
                if k
                in (
                    "id",
                    "source",
                    "provider",
                    "state",
                    "status",
                    "turn",
                    "attention",
                    "basis",
                    "updated",
                )
            }
            row["truncated"] = True
        result["sessions"].append(row)
        remaining -= size(row) + 2
    end = offset + len(result["sessions"])
    if end < len(rows):
        result["next_offset"] = end
    return result


async def overview(
    store,
    sessions,
    *,
    managed=False,
    provider=None,
    cwd=None,
    attention=False,
    limit=20,
    offset=0,
    max_bytes=OVERVIEW_BYTES,
):
    if provider is not None and provider not in PROVIDERS:
        raise PortError("Unknown provider")
    if cwd is not None and (not isinstance(cwd, str) or not Path(cwd).is_absolute()):
        raise PortError("Expected an absolute working directory")
    if type(offset) is not int or offset < 0:
        raise PortError("Expected a nonnegative offset")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise PortError("Expected limit from 1 to 100")
    if type(max_bytes) is not int or not 1024 <= max_bytes <= 65536:
        raise PortError("Expected max_bytes from 1024 to 65536")

    def include(name, directory):
        return (not provider or provider == name) and (
            not cwd or Path(directory).is_relative_to(cwd)
        )

    owners = {
        f"{r['provider']}:{r['native_id']}"
        for r in sessions
        if r["native_id"] and r["closed"] is None
    }
    rows = [managed_summary(store, r) for r in sessions if include(r["provider"], r["cwd"])]

    def external():
        return [
            native_summary(item)
            for item in native.scan(provider)
            if item.ref not in owners and include(item.provider, item.cwd)
        ]

    if not managed and provider != "echo":
        rows.extend(await asyncio.to_thread(external))
    for row in rows:
        if row["state"] in ATTENTION:
            row["attention"] = row["state"]
    if attention:
        rows = [row for row in rows if "attention" in row]
    return page(rows, offset, limit, max_bytes)
