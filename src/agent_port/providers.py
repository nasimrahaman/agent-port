"""One child process per turn. Native session IDs carry context across processes."""

import asyncio
import json
import os
import signal
import sys
from collections import deque
from contextlib import suppress
from dataclasses import dataclass

from .common import MAX_FRAME, PortError, frame, home


@dataclass
class Launch:
    argv: list[str]
    cwd: str
    env: dict[str, str]


def launch(session):
    sid = session["id"]
    env = dict(os.environ, AGP_HOME=str(home()), AGP_PARENT=sid)
    server = {
        "command": sys.executable,
        "args": ["-m", "agent_port.mcp", "--home", str(home()), "--parent", sid],
    }
    hint = (
        "You can delegate to child sessions with the agp MCP tools. "
        "Wait for their results and check their work. Only delegate when useful."
    )
    if session["provider"] == "claude":
        argv = [
            "claude",
            "-p",
            "--verbose",
            "--output-format",
            "stream-json",
            "--mcp-config",
            json.dumps({"mcpServers": {"agp": server}}),
            "--append-system-prompt",
            hint,
            "--allowedTools",
            "mcp__agp__*",
        ]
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
        argv = ["codex", "app-server", "-c", config]
    return Launch(argv, session["cwd"], env)


async def terminate(proc):
    """Stop the whole group, including MCP helpers, even on a cancelled turn."""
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


async def claude(proc, prompt, emit):
    proc.stdin.write(prompt.encode())
    await proc.stdin.drain()
    proc.stdin.close()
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


class Codex:
    """Small sequential app-server client. Server requests can interleave with responses."""

    def __init__(self, proc, emit):
        self.proc = proc
        self.emit = emit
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
                "clientInfo": {"name": "agent_port", "version": "0.1.0", "title": "agent-port"},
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

    async def run(self, session, prompt):
        thread = await asyncio.wait_for(self.start(session), 60)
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


async def run(session, prompt, emit):
    if session["provider"] == "echo":
        emit("message", prompt)
        return prompt
    spec = launch(session)
    try:
        proc = await asyncio.create_subprocess_exec(
            *spec.argv,
            cwd=spec.cwd,
            env=spec.env,
            start_new_session=True,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=MAX_FRAME,
        )
    except FileNotFoundError as e:
        raise PortError(f"Missing executable or working directory: {e.filename}") from e
    tail = bytearray()
    stderr = asyncio.create_task(collect_stderr(proc.stderr, tail))
    try:
        if session["provider"] == "claude":
            return await claude(proc, prompt, emit)
        return await Codex(proc, emit).run(session, prompt)
    except (PortError, BrokenPipeError, ConnectionResetError) as e:
        if proc.stdout.at_eof() and tail:
            raise PortError(f"{e}: {tail.decode(errors='replace').strip()}") from e
        raise
    finally:
        cleanup = asyncio.create_task(terminate(proc))
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            await cleanup
            raise
        finally:
            stderr.cancel()
            await asyncio.gather(stderr, return_exceptions=True)
