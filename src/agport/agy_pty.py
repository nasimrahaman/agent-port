"""Bridge Antigravity's interactive hooks to the managed PTY turn."""

import asyncio
import json
import shlex
import time
from pathlib import Path

from . import native
from .common import PortError, ProviderInterrupted


class Interactive:
    def __init__(self, spec, callback, result):
        # agy loads hooks.json from the same private workspace as MCP and rules.
        # Its --settings flag does not install command hooks.
        handler = {"type": "command", "command": shlex.join(callback)}
        hooks = {
            "agent-port": {name: [handler] for name in ("PreInvocation", "PostInvocation", "Stop")}
        }
        path = Path(spec.workspace.name) / ".agents" / "hooks.json"
        path.write_text(json.dumps(hooks), encoding="utf-8")
        self.result = result
        self.started = result.with_name("started")
        self.sid = None
        self.check_at = None

    def escaped(self):
        if self.started.exists():
            self.check_at = time.monotonic() + 1
            self.attempts = 6

    async def poll(self, emit):
        if self.sid is None and self.started.exists():
            self.sid = json.loads(self.started.read_bytes())["native"]
            emit("native", self.sid)
        # In 1.6.4 Escape can cancel generation without firing Stop. It can
        # also dismiss a dialog. Allow the provider to update its summary
        # and only interrupt if this exact conversation has gone idle.
        if not self.sid or self.check_at is None or time.monotonic() < self.check_at:
            return
        self.attempts -= 1
        self.check_at = time.monotonic() + 0.4 if self.attempts else None
        try:
            item = await asyncio.to_thread(native.resolve, "agy:" + self.sid)
        except (OSError, PortError):
            return
        if item.status == "open" and item.state == "idle" and not self.result.exists():
            raise ProviderInterrupted("Antigravity turn interrupted")

    def finish(self):
        self.started.unlink(missing_ok=True)
        self.check_at = None
        sid, self.sid = self.sid, None
        return sid


def final_response(transcript, sid, first_step):
    """Read only the final completed model record, never a tool result or an old reply."""
    root = native.provider_home("agy").resolve()
    logs = root / "brain" / sid / ".system_generated" / "logs"
    path = Path(transcript)
    if path.parent != logs or path.name not in ("transcript.jsonl", "transcript_full.jsonl"):
        return None
    if path.resolve() != path or not path.is_file():
        return None
    with path.open("rb") as stream:
        stream.seek(max(0, stream.seek(0, 2) - native.MAX_LINE - 1))
        tail = stream.read(native.MAX_LINE + 1).rstrip(b"\r\n")
    line = tail.rsplit(b"\n", 1)[-1]
    row = json.loads(line)
    if (
        isinstance(row, dict)
        and type(row.get("step_index")) is int
        and row["step_index"] >= first_step
        and row.get("type") == "PLANNER_RESPONSE"
        and row.get("source") == "MODEL"
        and row.get("status") == "DONE"
        and not row.get("tool_calls")
        and isinstance(row.get("content"), str)
        and row["content"].strip()
    ):
        return row["content"]
    return None


def hook(result, payload):
    """The CLI invokes these hooks synchronously, including for its subagents."""
    sid = payload.get("conversationId")
    if payload.get("rootConversationId", sid) != sid:
        return None
    if not isinstance(sid, str) or not native.UUID.fullmatch(sid):
        return result, {"error": "Invalid Antigravity conversation ID"}
    started = result.with_name("started")
    if payload["hookEventName"] == "PreInvocation":
        # A turn can invoke the model several times. Pin its first new step
        # and publish the ID early enough for interrupted turns to resume.
        if started.exists():
            return None
        return started, {"native": sid, "first_step": payload.get("initialNumSteps")}

    reason = payload.get("terminationReason")
    if reason == "USER_CANCELED":
        return result, {"native": sid, "interrupted": True}
    if payload.get("error") or reason not in (
        "NO_TOOL_CALL",
        "TERMINAL_STEP_TYPE",
        "INJECTED_RESPONSE",
    ):
        error = payload.get("error") or f"Antigravity stopped: {reason}"
        return result, {"native": sid, "error": str(error)[:4096]}
    try:
        start = json.loads(started.read_bytes())
        first = start["first_step"]
        if start["native"] == sid and type(first) is int and first >= 0:
            answer = final_response(payload["transcriptPath"], sid, first)
            if answer:
                return result, {"native": sid, "answer": answer}
    except (OSError, KeyError, ValueError, TypeError, RecursionError, RuntimeError):
        pass
    return result, {"native": sid, "error": "No current Antigravity reply in the hook transcript"}
