"""One controlling terminal per interactive worker. Provider callbacks end turns."""

import asyncio
import base64
import fcntl
import json
import os
import select
import shlex
import shutil
import struct
import sys
import tempfile
import termios
import time
import tty
from contextlib import suppress
from pathlib import Path

from . import permissions, pty_steering
from .common import PortError, ProviderInterrupted, home

# Keep the latest screen changes for a human joining mid-turn. Raw terminal
# bytes stay out of the replayable journal, the dashboard and the MCP tools.
HISTORY = 256 * 1024


def report(path, payload):
    if pty_steering.respond(path, payload):
        return
    if payload.get("type") == "agent-turn-complete":
        result = {
            "native": payload["thread-id"],
            "answer": payload.get("last-assistant-message"),
        }
    elif payload.get("hook_event_name") in ("Stop", "StopFailure"):
        result = {
            "native": payload["session_id"],
            "answer": payload.get("last_assistant_message"),
            "permission_mode": payload.get("permission_mode"),
        }
        if payload["hook_event_name"] == "StopFailure":
            result["error"] = (
                payload.get("error_details") or payload.get("error") or "Claude failed"
            )
    elif payload.get("hookEventName") in ("PreInvocation", "Stop"):
        from .agy_pty import hook

        update = hook(path, payload)
        if not update:
            return
        path, result = update
    else:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as out:
        json.dump(result, out)
    os.replace(out.name, path)


def set_size(fd, rows, columns):
    if not (1 <= rows <= 4096 and 1 <= columns <= 4096):
        raise PortError("Invalid terminal size")
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))


class Terminal:
    def __init__(self):
        self.directory = tempfile.TemporaryDirectory(prefix="tty-", dir=home())
        self.result = Path(self.directory.name) / "result"
        self.agy = None
        self.codex_socket = None
        self.native_id = None
        self.fd = None
        self.screen = bytearray()
        self.offset = 0
        self.writer = None
        self.last_seen = 0.0

    def codex_notify(self):
        command = [sys.executable, "-m", "agport.terminal", "report", str(self.result)]
        return ["-c", "notify=" + json.dumps(command)]

    async def start(self, spec, session, prompt):
        self.permission_mode = session.get("permission_mode")
        if not shutil.which(spec.argv[0], path=spec.env.get("PATH")):
            raise PortError(f"Missing executable: {spec.argv[0]}")
        helper = [sys.executable, "-m", "agport.terminal"]
        callback = [*helper, "report", str(self.result)]
        if session["provider"] == "codex":
            self.codex_socket = Path(spec.workspace.name) / "rpc.sock"
            self.native_id = session.get("native_id")
        elif session["provider"] == "claude":
            hook = {"type": "command", "command": shlex.join(callback)}
            hooks = {event: [{"hooks": [hook]}] for event in ("PostToolUse", "Stop", "StopFailure")}
            settings = {"hooks": hooks}
            if self.permission_mode == "bypass":
                # The daemon already checked the explicit grant. Scope this to the PTY.
                settings["skipDangerousModePermissionPrompt"] = True
            spec.argv.extend(["--settings", json.dumps(settings)])
        elif session["provider"] == "agy":
            from .agy_pty import Interactive

            self.agy = Interactive(spec, callback, self.result)
        else:
            raise PortError("Provider does not support a PTY")
        spec.argv.extend(["--prompt-interactive" if self.agy else "--", prompt])
        if spec.env.get("TERM", "dumb") == "dumb":
            spec.env["TERM"] = "xterm-256color"
        self.fd, slave = os.openpty()
        try:
            os.set_blocking(self.fd, False)
            set_size(self.fd, 36, 120)
            asyncio.get_running_loop().add_reader(self.fd, self.read)
            return await asyncio.create_subprocess_exec(
                *helper,
                "exec",
                *spec.argv,
                cwd=spec.cwd,
                env=spec.env,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                start_new_session=True,
            )
        finally:
            os.close(slave)

    def close(self):
        if self.fd is not None:
            asyncio.get_running_loop().remove_reader(self.fd)
            os.close(self.fd)
            self.fd = None
        self.directory.cleanup()

    def read(self):
        try:
            data = os.read(self.fd, 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            asyncio.get_running_loop().remove_reader(self.fd)
            return
        # The TUI may query the cursor position before drawing its first prompt.
        if b"\x1b[6n" in self.screen[-3:] + data and not self.attached():
            with suppress(OSError):
                os.write(self.fd, b"\x1b[1;1R")
        self.screen.extend(data)
        del self.screen[:-HISTORY]
        self.offset += len(data)

    def attached(self):
        return self.writer and time.monotonic() - self.last_seen < 5

    def exchange(self, turn, args):
        if self.fd is None or args.get("turn") != turn:
            raise PortError("Terminal turn changed")
        token = args["token"]
        if self.attached() and self.writer != token:
            raise PortError("Another operator is attached")
        if args.get("detach"):
            self.writer = None
            return {}
        self.writer = token
        self.last_seen = time.monotonic()
        if "size" in args:
            set_size(self.fd, *args["size"])
        data = base64.b64decode(args.get("data", ""), validate=True)
        count = 0
        if data:
            with suppress(BlockingIOError):
                count = os.write(self.fd, data)
                if self.agy and data == b"\x1b":
                    self.agy.escaped()
        start = max(args["after"], self.offset - len(self.screen))
        output = self.screen[start - self.offset :] if start < self.offset else b""
        return {"after": self.offset, "data": base64.b64encode(output).decode(), "written": count}

    async def paste(self, prompt):
        # Treat embedded newlines as pasted text. Never interpret escape sequences
        # in a managed prompt as keystrokes or permission dialog responses.
        data = b"\x1b[200~" + prompt.encode() + b"\x1b[201~"
        for chunk in (data, b"\r"):
            view = memoryview(chunk)
            while view:
                try:
                    view = view[os.write(self.fd, view) :]
                except BlockingIOError:
                    await asyncio.sleep(0.01)
            await asyncio.sleep(0.1)

    async def turn(self, proc, prompt, emit, *, first, channel=None):
        self.writer = None
        if not first:
            if self.result.exists() or (self.agy and self.agy.started.exists()):
                raise PortError(
                    "Unexpected terminal completion between turns. Check the conversation."
                )
            await self.paste(prompt)
        if channel:
            channel.open_pty(self)
        while not self.result.exists():
            if channel and channel.pending and not self.codex_socket:
                pty_steering.collect(channel)
            if self.agy:
                await self.agy.poll(emit)
            if proc.returncode is not None:
                raise PortError(
                    f"Interactive provider exited with code {proc.returncode} before reporting completion"
                )
            await asyncio.sleep(0.05)
        if channel:
            pty_steering.collect(channel)
            channel.close()
        result = json.loads(self.result.read_bytes())
        self.result.unlink()
        native = self.agy.finish() if self.agy else None
        if result.get("native") and result["native"] != native:
            emit("native", result["native"])
            self.native_id = result["native"]
        if "permission_mode" in result:
            emit("permission", permissions.claude(result["permission_mode"], self.permission_mode))
        if result.get("interrupted"):
            raise ProviderInterrupted("Interactive turn interrupted")
        if result.get("error"):
            raise PortError(str(result["error"]))
        if result["answer"] is None:
            raise PortError("Provider completed without an assistant message")
        emit("message", result["answer"])
        return result["answer"]


def attach(client, ref):
    """Relay one active turn to an operator's TTY. Ctrl-] always detaches locally."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise PortError("Interactive attachment requires a local terminal")
    if client.parent:
        raise PortError("Only the operator can attach interactively")
    row = client.call("show", session=ref)
    if row["backend"] != "pty" or row["status"] != "running":
        raise PortError("Interactive attachment requires a running PTY turn")
    params = {"session": row["id"], "turn": row["turn"], "token": os.urandom(16).hex()}
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    cursor, size, pending = 0, None, b""
    try:
        tty.setraw(fd)
        while True:
            columns, rows = os.get_terminal_size(fd)
            columns, rows = columns or 120, rows or 36
            change = {"size": [rows, columns]} if size != (rows, columns) else {}
            size = rows, columns
            try:
                reply = client.call(
                    "terminal",
                    **params,
                    after=cursor,
                    data=base64.b64encode(pending).decode(),
                    **change,
                )
            except PortError:
                current = client.call("show", session=row["id"])
                if current["status"] != "running" or current["turn"] != row["turn"]:
                    return
                raise
            pending = pending[reply["written"] :]
            cursor = reply["after"]
            sys.stdout.buffer.write(base64.b64decode(reply["data"]))
            sys.stdout.buffer.flush()
            if pending:
                time.sleep(0.01)
            elif select.select([fd], [], [], 0.05)[0]:
                data = os.read(fd, 4096)
                if not data or b"\x1d" in data:
                    return
                if b"\x03" in data:
                    client.call("interrupt", session=row["id"], turn=row["turn"])
                    return
                pending += data
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\x1b[?2004l\x1b[?1049l\x1b[?25h\x1b[0m\n")
        sys.stdout.flush()
        with suppress(PortError):
            client.call("terminal", **params, detach=True)


if __name__ == "__main__":
    if sys.argv[1] == "report":
        report(
            Path(sys.argv[2]),
            json.loads(sys.argv[3]) if len(sys.argv) > 3 else json.load(sys.stdin),
        )
    elif sys.argv[1] == "exec":
        # Set the controlling terminal after setsid, without a preexec_fn in the
        # multi-threaded daemon. exec preserves the supervised PID and group.
        fcntl.ioctl(0, termios.TIOCSCTTY, 0)
        os.execvp(sys.argv[2], sys.argv[2:])
