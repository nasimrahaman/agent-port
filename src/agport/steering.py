"""A single managed turn owns the input channel. Its provider loop owns stdout."""

import asyncio
import uuid

from .common import PortError, frame


def claude_input(prompt):
    return {
        "type": "user",
        "message": {"role": "user", "content": prompt},
        "parent_tool_use_id": None,
        "session_id": "",
    }


def codex_input(prompt):
    return [{"type": "text", "text": prompt, "text_elements": []}]


class Steering:
    """Serialize writes, correlate acknowledgements and never target a later turn."""

    def __init__(self, record):
        self.record = record
        self.ready = asyncio.Event()
        self.lock = asyncio.Lock()
        self.stream = None
        self.terminal = None
        self.turn_id = None
        self.pending = {}
        self.closed = False
        self.unconfirmed = False

    def open(self, proc, *, thread=None, turn_id=None):
        if self.closed:
            return
        if thread is not None and not turn_id:
            raise PortError("Codex did not return an active turn ID")
        self.stream = proc.stdin
        self.thread = thread
        self.turn_id = turn_id
        self.ready.set()

    def close(self):
        self.closed = True
        self.ready.set()
        for key in list(self.pending):
            self.resolve(key, "unconfirmed")

    def open_pty(self, terminal):
        self.terminal = terminal
        self.ready.set()

    def resolve(self, key, delivery, error=None):
        seq, reply = self.pending.pop(key)
        self.record("steer_" + delivery, str(seq))
        if delivery == "unconfirmed":
            self.unconfirmed = True
        reply.set_result({"delivery": delivery, **({"error": error} if error else {})})

    def codex_response(self, msg):
        key = msg.get("id")
        if key not in self.pending:
            return
        if "error" in msg:
            self.resolve(key, "rejected", "Codex rejected the correction. Check the active turn.")
        elif isinstance(msg.get("result"), dict) and msg["result"].get("turnId") == self.turn_id:
            self.resolve(key, "delivered")
        else:
            self.resolve(key, "unconfirmed")

    def claude_event(self, event):
        # A queued lifecycle notification only confirms receipt by the CLI.
        if event.get("type") == "command_lifecycle" and event.get("state") == "started":
            key = event.get("command_uuid")
        elif (
            event.get("type") == "user"
            and event.get("isReplay")
            and not event.get("parent_tool_use_id")
        ):
            key = event.get("uuid")
        else:
            return False
        if key not in self.pending:
            return False
        self.resolve(key, "delivered")
        return True

    async def submit(self, prompt):
        try:
            await asyncio.wait_for(self.ready.wait(), 15)
            await asyncio.wait_for(self.lock.acquire(), 15)
        except asyncio.TimeoutError:
            raise PortError("Steering channel not ready. No correction sent.") from None
        try:
            if self.closed or (self.stream and self.stream.is_closing()):
                raise PortError("Turn ended before steering. No correction sent.")
            if self.terminal and self.terminal.result.exists():
                raise PortError("Terminal turn ended before steering. No correction sent.")
            if len(self.pending) >= 32:
                raise PortError("Too many pending corrections. Wait for delivery.")
            key = str(uuid.uuid4())
            seq = self.record("steer", prompt)
            reply = asyncio.get_running_loop().create_future()
            self.pending[key] = (seq, reply)
            try:
                if self.terminal:
                    from .pty_steering import submit

                    await submit(self, key, seq, prompt)
                else:
                    await self.write_prompt(key, prompt)
            except PortError as exc:
                if key in self.pending:
                    self.resolve(key, "rejected", str(exc))
            except (OSError, asyncio.TimeoutError, RuntimeError):
                if key in self.pending:
                    self.resolve(key, "unconfirmed")
            # Claude can defer the replay until after a long model call. Codex
            # normally acknowledges the RPC immediately on the same connection.
            if self.turn_id is not None and not reply.done():
                await asyncio.wait({reply}, timeout=5)
            result = reply.result() if reply.done() else {"delivery": "pending"}
            action = "rejected" if result["delivery"] == "rejected" else "steered"
            return {"action": action, "seq": seq, **result}
        finally:
            self.lock.release()

    async def write_prompt(self, key, prompt):
        if self.turn_id is None:
            message = {**claude_input(prompt), "uuid": key}
        else:
            message = {
                "id": key,
                "method": "turn/steer",
                "params": {
                    "threadId": self.thread,
                    "expectedTurnId": self.turn_id,
                    "input": codex_input(prompt),
                },
            }
        self.stream.write(frame(message))
        await asyncio.wait_for(self.stream.drain(), 5)
