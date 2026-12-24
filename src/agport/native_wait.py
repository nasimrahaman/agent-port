"""Read-only waits for externally owned provider transcripts."""

import asyncio
import os

from . import native
from .common import LONG_POLL, PortError


def identity(stat):
    return f"{stat.st_dev}:{stat.st_ino}"


def capture(item):
    """Arm before dispatch. A reply can be on disk before the transport acknowledges."""
    anchor = {"after": 0, "busy": item.state == "busy"}
    if item.path:
        stat = item.path.stat()
        anchor.update(after=stat.st_size, file_id=identity(stat))
        if item.provider == "agy":
            anchor["after"] = native.inspect(item, limit=1)["cursor"]
    return anchor


def peer_match(row, expected):
    """Some inbox posts are metadata. Compare only, never return the envelope."""
    origin = row.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "peer":
        return None
    pid = origin.get("verifiedPeerPid")
    if pid is not None and str(pid) != str(os.getpid()):
        return False
    content = row["message"].get("content")
    if origin.get("body") == expected or content == expected:
        return True
    return pid is not None and isinstance(content, str) and expected in content


class Watch:
    def __init__(self, item, *, after=None, file_id=None, busy=False, turn_id=None, expect=None):
        self.item = item
        self.latest = after is None and turn_id is None
        self.offset = after or 0
        self.start = self.offset
        self.file_id = file_id
        self.target = turn_id
        self.turn = None
        self.busy = busy or item.state == "busy"
        self.expect = expect
        # An already-running Claude turn may finish while our post is still queued.
        self.matched = not (busy and expect is not None)
        self.text = None
        self.result = None

    def finish(self, evidence, *, answer=None, status="completed", error=None):
        if status == "completed" and not answer:
            status, error = "failed", "Turn ended without a visible final message"
        self.result = {
            "session": self.item.ref,
            "turn": None,
            "turn_id": self.turn,
            "status": status,
            "answer": answer,
            "error": error,
            "evidence": evidence,
            "attribution": "turn_id" if self.turn else "observed",
        }
        if self.expect is not None:
            self.result.update(attribution="inferred", confirmed=False)

    def codex(self, row, start):
        if row.get("type") != "event_msg" or not isinstance(row.get("payload"), dict):
            return
        data = row["payload"]
        kind, tid = data.get("type"), data.get("turn_id")
        if not isinstance(tid, str) or not tid:
            tid = None
        if kind == "task_started":
            # Replaying from this boundary on another RPC preserves same-turn
            # fallback text when task_complete omits last_agent_message.
            if self.latest:
                self.start = start
            if not self.latest and self.target is None:
                self.target = tid
            self.turn = tid
            self.text = self.result = None
            return
        if kind in ("task_complete", "turn_aborted", "turn_failed", "task_failed"):
            if self.target and tid != self.target:
                return
            if tid != self.turn:
                self.text = None
            self.turn = tid
            if kind == "task_complete":
                answer = data.get("last_agent_message")
                self.finish(
                    kind, answer=answer if isinstance(answer, str) and answer else self.text
                )
            elif kind == "turn_aborted":
                self.finish(kind, status="interrupted", error="Codex turn interrupted")
            else:
                self.finish(kind, status="failed", error="Codex turn failed")
            return
        message = native.message(self.item, row)
        if not message:
            return
        role, text = message
        if self.result and role == "prompt":
            self.result = self.turn = None
        part = data.get("item") if kind == "item_completed" else data
        # Only use a final message from this turn as a fallback. Tool output and
        # commentary must never stand in for a missing final answer.
        self.text = (
            text if role == "message" and part.get("phase") in (None, "final_answer") else None
        )

    def claude(self, row):
        if (
            row.get("isSidechain")
            or row.get("sessionId", self.item.native_id) != self.item.native_id
        ):
            return
        msg = row.get("message")
        if not isinstance(msg, dict):
            return
        if row.get("isMeta"):
            if self.expect is not None and row.get("type") == "user":
                matched = peer_match(row, self.expect)
                if matched is not None:
                    self.matched = matched
                    self.text = None
            return
        message = native.message(self.item, row)
        if row.get("type") == "user":
            if message and message[0] == "prompt" and self.expect is not None:
                self.matched = message[1].strip() == self.expect.strip()
            self.result = self.text = None
            return
        if row.get("type") != "assistant" or not self.matched:
            return
        self.result = self.text = None
        stop = msg.get("stop_reason")
        if row.get("isApiErrorMessage") or stop == "max_tokens":
            self.finish(
                "api_error" if row.get("isApiErrorMessage") else stop,
                status="failed",
                error="Claude turn failed or was truncated",
            )
        elif message and message[0] == "message":
            if stop == "end_turn":
                self.finish(stop, answer=message[1])
            elif stop is None and not any(
                isinstance(block, dict) and block.get("type") == "tool_use"
                for block in (msg["content"] if isinstance(msg.get("content"), list) else ())
            ):
                self.text = message[1]

    def read(self):
        item = self.item
        if not item.path:
            return
        with item.path.open("rb") as stream:
            stat = os.fstat(stream.fileno())
            if (self.file_id and identity(stat) != self.file_id) or self.offset > stat.st_size:
                raise PortError("Transcript replaced or truncated. Inspect before retrying.")
            self.file_id = identity(stat)
            if self.offset:
                stream.seek(self.offset - 1)
                if stream.read(1) != b"\n":
                    # A send or --next can take its snapshot mid-write. Skip the old fragment.
                    while True:
                        chunk = stream.readline(native.MAX_LINE)
                        if chunk.endswith(b"\n"):
                            break
                        if len(chunk) < native.MAX_LINE:
                            return
                    self.offset = stream.tell()
            for start, end, row in native.records(stream):
                self.offset = end
                if item.provider == "codex":
                    self.codex(row, start)
                else:
                    self.claude(row)
                if self.result and not self.latest:
                    break
        if self.latest:
            # Busy can precede the transcript append for the new prompt.
            if item.provider == "claude" and item.status == "open" and item.state == "busy":
                self.result = self.text = None
            self.latest = False
            self.target = self.turn
            if not self.target:
                self.start = self.offset
            if item.provider == "claude":
                self.text = None
        if self.text and self.busy and item.provider == "claude" and item.state == "idle":
            self.finish("busy_to_idle", answer=self.text)

    def poll(self):
        if (
            self.item.provider == "agy"
            or not self.item.path
            or (self.item.provider == "claude" and self.text)
        ):
            self.item = native.resolve(self.item.ref)
            self.busy |= self.item.state == "busy"
        if self.item.provider == "agy":
            if self.item.path:
                current = identity(self.item.path.stat())
                if self.file_id and current != self.file_id:
                    raise PortError("Antigravity transcript was replaced")
                self.file_id = current
                page = native.inspect(self.item, limit=1)
                if self.item.state == "idle" and page["cursor"] > self.start:
                    event = page["events"][-1]
                    if event["kind"] == "message":
                        self.finish("agy_idle", answer=event["text"])
        else:
            self.read()
        if self.result:
            return self.result
        if not self.target:
            self.target = self.turn
        return {
            "session": self.item.ref,
            "turn": None,
            "turn_id": self.target,
            "status": "running",
            "answer": None,
            "error": None,
            "after": self.start,
            "file_id": self.file_id,
            "busy": self.busy,
        }


async def wait(
    session,
    *,
    timeout=LONG_POLL,
    next=False,
    after=None,
    turn_id=None,
    file_id=None,
    busy=False,
    expect=None,
):
    if not 0 <= timeout <= LONG_POLL:
        raise PortError(f"timeout must be between 0 and {LONG_POLL}")
    if after is not None and (type(after) is not int or after < 0):
        raise PortError("Expected a nonnegative transcript cursor")
    if expect is not None and (not isinstance(expect, str) or not expect.strip()):
        raise PortError("Expected a nonempty prompt for Claude reply matching")
    if next and (after is not None or turn_id is not None):
        raise PortError("--next cannot be combined with a cursor or turn ID")
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    try:
        item = await asyncio.to_thread(native.resolve, session)
        if turn_id is not None and (
            item.provider != "codex" or not isinstance(turn_id, str) or not turn_id
        ):
            raise PortError("--turn-id requires a Codex turn ID")
        anchor = capture(item) if next else {"after": after, "file_id": file_id, "busy": busy}
        watch = Watch(item, turn_id=turn_id, expect=expect, **anchor)
        while True:
            result = await asyncio.to_thread(watch.poll)
            if result["status"] != "running":
                return result
            if item.status == "saved" and after is None and not next:
                raise PortError("No matching completed turn in saved transcript")
            remaining = deadline - loop.time()
            if remaining <= 0:
                return result
            await asyncio.sleep(min(0.2, remaining))
    except OSError as exc:
        raise PortError("Transcript unavailable. Inspect the session before retrying.") from exc
