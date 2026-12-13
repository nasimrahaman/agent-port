"""Managed provider processes, one active turn at a time per session."""

import asyncio
import json
import os
import signal
import sys
from collections import deque
from contextlib import suppress
from dataclasses import dataclass

from . import __version__
from .common import MAX_FRAME, PortError, frame, home, select_backend


@dataclass
class Launch:
    argv: list[str]
    cwd: str
    env: dict[str, str]


def launch(session):
    sid = session["id"]
    backend = select_backend(session["provider"], session.get("backend"))
    env = dict(os.environ, AGP_HOME=str(home()), AGP_PARENT=sid)
    server = {
        "command": sys.executable,
        "args": ["-m", "agport.mcp", "--home", str(home()), "--parent", sid],
    }
    hint = (
        "You can delegate to child sessions with the agp MCP tools. "
        "Wait for their results and check their work. Only delegate when useful."
    )
    if session["provider"] == "claude":
        argv = ["claude"]
        if backend == "exec":
            argv.append("-p")
        if backend == "protocol":
            argv.extend(["--input-format", "stream-json"])
        if backend != "pty":
            argv.extend(["--verbose", "--output-format", "stream-json"])
        argv.extend(
            [
                "--mcp-config",
                json.dumps({"mcpServers": {"agp": server}}),
                "--append-system-prompt",
                hint,
                "--allowedTools",
                "mcp__agp__*",
            ]
        )
        if session["native_id"]:
            argv.extend(["--resume", session["native_id"]])
        if session["model"]:
            argv.extend(["--model", session["model"]])
    else:
        # Only the injected, descendant-scoped server may run without prompting.
        # With approvalPolicy=never Codex rejects MCP calls that need a prompt.
        server["default_tools_approval_mode"] = "approve"
        # CLI overrides take TOML values. Strings and arrays of strings are JSON-compatible.
        config = (
            "mcp_servers.agp={"
            + ",".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in server.items())
            + "}"
        )
        if backend == "protocol":
            argv = ["codex", "app-server", "-c", config]
        else:
            argv = ["codex", "-c", config]
            if backend == "exec":
                argv.extend(["-a", "never", "exec", "--json", "--sandbox", "workspace-write"])
            else:
                # The TUI must own its local session rather than joining a shared daemon.
                argv.append("--no-daemon")
            if session["model"]:
                argv.extend(["--model", session["model"]])
            if session["native_id"]:
                argv.extend(["resume", session["native_id"]])
            if backend == "exec":
                argv.append("-")
    return Launch(argv, session["cwd"], env)


async def terminate(proc):
    """Stop the whole group, including MCP helpers, even on a cancelled turn."""
    # An idle process may have exited long ago and its PID may have been recycled.
    if proc.returncode is not None:
        return
    if proc.stdin:
        proc.stdin.close()
    # Give the harness time to flush history on EOF. Bound the grace period
    # even if a grandchild has inherited the stdout pipe.
    for sig, grace in [(signal.SIGTERM, 0.4), (signal.SIGKILL, 1.5)]:
        for _ in range(round(grace / 0.05)):
            if proc.returncode is not None:
                break
            await asyncio.sleep(0.05)
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, sig)
    for _ in range(40):
        if proc.returncode is not None:
            return
        await asyncio.sleep(0.05)
    raise PortError("Provider did not exit after SIGKILL")


async def collect_stderr(stream, tail):
    while chunk := await stream.read(4096):
        tail.extend(chunk)
        del tail[:-2048]


async def receive(proc):
    while line := await proc.stdout.readline():
        if line.strip():
            data = json.loads(line)
            if not isinstance(data, dict):
                raise PortError("Expected a JSON object from provider")
            return data
    raise PortError("Provider exited without completing the turn")


async def write(proc, data):
    proc.stdin.write(frame(data))
    await proc.stdin.drain()


async def send_text(proc, prompt):
    proc.stdin.write(prompt.encode())
    await proc.stdin.drain()
    proc.stdin.close()


async def claude(proc, prompt, emit, streaming):
    if streaming:
        await write(
            proc,
            {
                "type": "user",
                "message": {"role": "user", "content": prompt},
                "parent_tool_use_id": None,
                "session_id": "",
            },
        )
    else:
        await send_text(proc, prompt)
    while True:
        event = await receive(proc)
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            emit("native", event["session_id"])
        elif kind == "assistant":
            for block in event["message"]["content"]:
                if block["type"] == "text":
                    emit("message", block["text"])
                elif block["type"] == "tool_use":
                    emit("tool", block["name"])
        elif kind == "result":
            if event.get("is_error") or event.get("subtype") != "success":
                raise PortError(event.get("result") or str(event.get("errors") or event["subtype"]))
            for denial in event.get("permission_denials", []):
                emit("denied", denial.get("tool_name", "unknown"))
            return event.get("result", "")


async def codex_exec(proc, prompt, emit):
    await send_text(proc, prompt)
    answer = ""
    while True:
        event = await receive(proc)
        kind = event.get("type")
        if kind == "thread.started":
            emit("native", event["thread_id"])
        elif kind == "item.completed":
            item = event["item"]
            if item["type"] == "agent_message":
                answer = item["text"]
                emit("message", answer)
            elif item["type"] in (
                "command_execution",
                "file_change",
                "mcp_tool_call",
                "web_search",
            ):
                emit("tool", item.get("tool") or item["type"])
        elif kind == "turn.failed":
            raise PortError((event.get("error") or {}).get("message") or "Codex turn failed")
        elif kind == "turn.completed":
            return answer


class Codex:
    """Small sequential app-server client. Server requests can interleave with responses."""

    def __init__(self, proc):
        self.proc = proc
        self.thread = None
        self.serial = 0
        self.early = deque()

    async def read(self):
        while True:
            msg = await receive(self.proc)
            if "id" not in msg or "method" not in msg:
                return msg
            method = msg["method"]
            self.emit("denied", method)
            if method in (
                "item/commandExecution/requestApproval",
                "item/fileChange/requestApproval",
            ):
                reply = {"result": {"decision": "decline"}}
            else:
                reply = {"error": {"code": -32601, "message": "No interactive handler"}}
            await write(self.proc, {"id": msg["id"], **reply})

    async def request(self, method, params):
        self.serial += 1
        await write(self.proc, {"id": self.serial, "method": method, "params": params})
        while True:
            msg = await self.read()
            if msg.get("id") != self.serial:
                # A fast turn can produce events before the start response.
                if method == "turn/start" and msg.get("method") in (
                    "item/completed",
                    "turn/completed",
                ):
                    self.early.append(msg)
                continue
            if "error" in msg:
                raise PortError(msg["error"]["message"])
            return msg["result"]

    async def start(self, session):
        await self.request(
            "initialize",
            {
                "clientInfo": {"name": "agport", "version": __version__, "title": "agent-port"},
            },
        )
        await write(self.proc, {"method": "initialized"})
        params = {
            "cwd": session["cwd"],
            "sandbox": "workspace-write",
            "approvalPolicy": "never",
        }
        if session["model"]:
            params["model"] = session["model"]
        if session["native_id"]:
            params["threadId"] = session["native_id"]
            reply = await self.request("thread/resume", params)
        else:
            reply = await self.request("thread/start", params)
        thread = reply["thread"]["id"]
        self.emit("native", thread)
        return thread

    async def run(self, session, prompt, emit):
        self.emit = emit
        if self.thread is None:
            self.thread = await asyncio.wait_for(self.start(session), 60)
        thread = self.thread
        result = await self.request(
            "turn/start",
            {
                "threadId": thread,
                "input": [{"type": "text", "text": prompt, "text_elements": []}],
            },
        )
        turn_id = result["turn"]["id"]
        try:
            return await self.follow(thread, turn_id)
        except asyncio.CancelledError:
            with suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(
                    write(
                        self.proc,
                        {
                            "id": self.serial + 1,
                            "method": "turn/interrupt",
                            "params": {"threadId": thread, "turnId": turn_id},
                        },
                    ),
                    0.5,
                )
            raise

    async def follow(self, thread, turn_id):
        answer = ""
        while True:
            msg = self.early.popleft() if self.early else await self.read()
            params = msg.get("params", {})
            if params.get("threadId") != thread:
                continue
            if msg["method"] == "item/completed" and params.get("turnId") == turn_id:
                item = params["item"]
                kind = item["type"]
                if kind == "agentMessage":
                    answer = item["text"]
                    self.emit("message", answer)
                elif kind in (
                    "commandExecution",
                    "fileChange",
                    "mcpToolCall",
                    "webSearch",
                    "collabAgentToolCall",
                    "dynamicToolCall",
                ):
                    self.emit("tool", item.get("tool") or kind)
            if msg["method"] == "turn/completed" and params["turn"]["id"] == turn_id:
                turn = params["turn"]
                if turn["status"] != "completed":
                    raise PortError((turn.get("error") or {}).get("message") or turn["status"])
                return answer


class Worker:
    """A session's live process. The journal owns the durable resume ID."""

    def __init__(self):
        self.proc = None
        self.stderr = None
        self.tail = bytearray()
        self.codex = None
        self.terminal = None

    @property
    def pid(self):
        if self.proc and self.proc.returncode is None:
            return self.proc.pid
        return None

    async def start(self, session, prompt):
        spec = launch(session)
        if session["backend"] == "pty":
            from .terminal import Terminal

            self.terminal = Terminal()
            self.proc = await self.terminal.start(spec, session, prompt)
            return
        self.proc = await asyncio.create_subprocess_exec(
            *spec.argv,
            cwd=spec.cwd,
            env=spec.env,
            start_new_session=True,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=MAX_FRAME,
        )
        self.stderr = asyncio.create_task(collect_stderr(self.proc.stderr, self.tail))
        if session["provider"] == "codex" and session["backend"] == "protocol":
            self.codex = Codex(self.proc)

    async def run(self, session, prompt, emit):
        first = self.proc is None
        self.tail.clear()
        if first:
            await self.start(session, prompt)
        try:
            if self.terminal:
                return await self.terminal.turn(self.proc, prompt, emit, first=first)
            if self.codex:
                return await self.codex.run(session, prompt, emit)
            if session["provider"] == "claude":
                return await claude(self.proc, prompt, emit, session["backend"] == "protocol")
            return await codex_exec(self.proc, prompt, emit)
        except (PortError, BrokenPipeError, ConnectionResetError) as e:
            if self.tail and self.proc.stdout and self.proc.stdout.at_eof():
                raise PortError(f"{e}: {self.tail.decode(errors='replace').strip()}") from e
            raise

    async def close(self):
        # Even cancellation during normal cleanup must reap the process group.
        if self.terminal:
            self.terminal.close()
        if not self.proc:
            return
        cleanup = asyncio.create_task(terminate(self.proc))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise
        finally:
            if self.stderr:
                self.stderr.cancel()
                await asyncio.gather(self.stderr, return_exceptions=True)
