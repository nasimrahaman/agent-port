"""Managed provider processes, one active turn at a time per session."""

import asyncio
import json
import os
import shlex
import signal
import sys
import tempfile
from codecs import BOM_UTF8
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__, context, permissions, session_skills
from .adapters import ADAPTERS
from .budgets import BudgetExceeded
from .common import MAX_FRAME, PortError, frame, home, select_backend
from .endpoints import Endpoints
from .event_mapping import CODEX_METHODS
from .steering import claude_input, codex_input


@dataclass(repr=False)
class Launch:
    argv: list[str]
    cwd: str
    env: dict[str, str]
    workspace: tempfile.TemporaryDirectory | None = None
    codex_server: list[str] | None = None
    codex_skill_roots: list[str] = field(default_factory=list)
    servers: dict = field(default_factory=dict)
    approved: list[str] = field(default_factory=list)
    approved_tools: dict[str, list[str]] = field(default_factory=dict)
    denied_tools: dict[str, list[str]] = field(default_factory=dict)


def write_config(path, data):
    with path.open("x", encoding="utf-8") as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(data, stream)


def configure_mcp(provider, spec, definitions):
    for name, definition in definitions.items():
        server = definition.copy()
        approval = server.pop("approve_tools", False)
        if isinstance(approval, list):
            spec.approved_tools[name] = [
                t
                for t in approval
                if t in server.get("allowed_tools", approval)
                and t not in server.get("denied_tools", ())
            ]
        elif approval:
            spec.approved.append(name)
        if denied := server.get("denied_tools"):
            spec.denied_tools[name] = denied
        if "allowed_tools" in server or "denied_tools" in server:
            # Authorize calls at the MCP boundary even in bypass mode. Only
            # the relay gets this server's headers or environment.
            if not spec.workspace:
                spec.workspace = tempfile.TemporaryDirectory(prefix="agp-mcp-")
            path = Path(spec.workspace.name) / f"{name}.filter.json"
            write_config(path, server)
            script = Path(__file__).with_name("_mcp_filter.py")
            server = {"command": sys.executable, "args": ["-I", str(script), str(path)]}
            if provider == "codex":
                # The relay can take longer to start than Codex's optional server grace period.
                server["required"] = True
        elif "url" in server:
            if provider == "claude":
                server["type"] = "http"
            elif provider == "agy":
                server["serverUrl"] = server.pop("url")
        spec.servers[name] = server


def agp_tools(session):
    if session.get("no_agp_tools"):
        return None, ""
    args = ["-m", "agport.mcp", "--home", str(home())]
    if session_skills.native(session):
        args.extend(("--skill-mode", "native"))
    for skill in session.get("skills", []):
        args.extend(("--skill", skill["name"]))
    for name in session.get("mcp", []):
        args.extend(("--mcp", name))
    server = {"command": sys.executable, "args": [*args, "--parent", session["id"]]}
    if session.get("max_children") == 0:
        hint = "AGP delegation is disabled for this session."
    else:
        hint = (
            "You can delegate to child sessions with the agp MCP tools. "
            "Wait for their results and check their work. Only delegate when useful."
        )
    return server, hint


def launch(session, *, schema_path=None, endpoint=None, prompt=None):
    permissions.check_bypass(session)
    sid = session.get("id")
    backend = select_backend(session["provider"], session.get("backend"))
    endpoint = endpoint or Endpoints().for_session(session)
    endpoint.require_key()
    env = endpoint.env.copy()
    if sid:
        env.update(AGP_HOME=str(home()), AGP_PARENT=sid)
    server, hint = agp_tools(session)
    effort = session.get("turn_effort", session.get("effort"))
    directories = session.get("add_dirs", [])
    for folder in directories:
        if not Path(folder).is_dir() or str(Path(folder).resolve()) != folder:
            raise PortError(f"Extra directory changed or unavailable: {folder}")
    spec = Launch(endpoint.args.copy(), session["cwd"], env)
    if server:
        spec.approved.append("agp")
    adapter = ADAPTERS[session["provider"]]
    try:
        configure_mcp(session["provider"], spec, endpoint.mcp_servers)
        spec.argv = adapter.command(
            {**session, "backend": backend}, spec, server, hint, effort, schema_path, prompt
        )
    except Exception:
        if spec.workspace:
            spec.workspace.cleanup()
        raise
    return spec


def claude_command(session, spec, server, hint, effort):
    backend = session["backend"]
    instructions = session.get("instructions")
    directories = session.get("add_dirs", [])
    argv = ["claude", *spec.argv]
    if session.get("strict_mcp"):
        argv.append("--strict-mcp-config")
    if "turn_budget_usd" in session:
        argv.extend(["--max-budget-usd", session["turn_budget_usd"]])
    mode = session.get("permission_mode")
    if mode == "bypass":
        argv.append("--dangerously-skip-permissions")
    elif mode in permissions.CLAUDE_MODES:
        argv.extend(["--permission-mode", permissions.CLAUDE_MODES[mode]])
    if backend == "exec":
        argv.append("-p")
    if backend == "protocol":
        argv.extend(["--input-format", "stream-json", "--replay-user-messages"])
    if backend != "pty":
        argv.extend(["--verbose", "--output-format", "stream-json"])
    config = {"mcpServers": {"agp": server, **spec.servers} if server else spec.servers}
    if not spec.workspace and (session_skills.native(session) or spec.servers):
        spec.workspace = tempfile.TemporaryDirectory(
            dir=home() if session.get("id") else None, prefix="claude-"
        )
    if spec.servers:
        path = Path(spec.workspace.name) / "mcp.json"
        write_config(path, config)
    if config["mcpServers"]:
        argv.extend(["--mcp-config", str(path) if spec.servers else json.dumps(config)])
    if hint or instructions:
        argv.extend(["--append-system-prompt", "\n\n".join(filter(None, (hint, instructions)))])
    # --allowedTools approves requests. Only --tools limits the built-in catalog.
    approved = [f"mcp__{name}__*" for name in spec.approved]
    approved.extend(
        f"mcp__{name}__{tool}" for name, tools in spec.approved_tools.items() for tool in tools
    )
    # Legacy allowed_tools selected and preapproved the same built-ins.
    selected = session.get("builtin_tools", session.get("allowed_tools"))
    if selected is not None:
        argv.extend(["--tools", ",".join(selected)])
    approved.extend(session.get("approved_tools", session.get("allowed_tools", [])))
    if approved:
        argv.extend(["--allowedTools", *approved])
    if denied := session.get("disallowed_tools"):
        argv.extend(["--disallowedTools", *denied])
    if session.get("continue_session"):
        argv.append("--continue")
    if session.get("ephemeral"):
        argv.append("--no-session-persistence")
    if session["native_id"]:
        argv.extend(["--resume", session["native_id"]])
    if session["model"]:
        argv.extend(["--model", session["model"]])
    if effort:
        argv.extend(["--effort", effort])
    if directories:
        argv.extend(["--add-dir", *directories])
    if session_skills.native(session):
        plugin = Path(spec.workspace.name)
        manifest = plugin / ".claude-plugin" / "plugin.json"
        manifest.parent.mkdir()
        manifest.write_text(json.dumps({"name": "agp", "version": "1.0.0"}), encoding="utf-8")
        session_skills.stage(session["skills"], plugin / "skills")
        argv.extend(["--plugin-dir", str(plugin)])
    if schema := session.get("output_schema"):
        argv.extend(["--json-schema", json.dumps(schema, ensure_ascii=False)])
    return argv


def codex_command(session, spec, server, effort, schema_path):
    backend = session["backend"]
    skills = session["skills"] if session_skills.native(session) else []
    plain = [skill for skill in skills if session_skills.needs_header(skill)]
    instructions = session.get("instructions")
    directories = session.get("add_dirs", [])
    remote = backend == "pty" or (bool(skills) and backend == "exec")
    mode = session.get("permission_mode")
    if not spec.workspace and (
        remote or plain or any(s.get("env") or s.get("headers") for s in spec.servers.values())
    ):
        spec.workspace = tempfile.TemporaryDirectory(prefix="agp-codex-")
    # Keep authored skills live at their original roots. Only plain Markdown
    # needs a private copy, and its temporary path must never enter the journal.
    staged = {}
    if plain:
        destination = Path(spec.workspace.name) / "skills"
        session_skills.stage(plain, destination)
        staged = {s["name"]: str(destination / s["name"]) for s in plain}
    spec.codex_skill_roots = [staged.get(s["name"], s["path"]) for s in skills]
    overrides = []
    servers = {"agp": server, **spec.servers} if server else spec.servers
    for name, entry in servers.items():
        if "headers" in entry:
            # Codex can persist inherited environment variables in shell snapshots.
            path = Path(spec.workspace.name) / f"{name}.json"
            write_config(path, entry.pop("headers"))
            entry["http_headers_helper"] = shlex.join(["/bin/cat", str(path)])
        elif entry.get("env"):
            # Codex -c is visible in ps. A small exec shim supports per-server
            # variable renaming without exporting secrets to the CLI or siblings.
            path = Path(spec.workspace.name) / f"{name}.json"
            write_config(path, entry)
            script = Path(__file__).with_name("_mcp_exec.py")
            entry = {"command": sys.executable, "args": ["-I", "-S", str(script), str(path)]}
        if name in spec.approved:
            entry["default_tools_approval_mode"] = "approve"
        # CLI overrides take TOML values. Strings and arrays of strings are JSON-compatible.
        fields = ",".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in entry.items())
        if approved := spec.approved_tools.get(name):
            rules = ",".join(json.dumps(tool) + '={approval_mode="approve"}' for tool in approved)
            fields += ",tools={" + rules + "}"
        overrides.extend(["-c", f"mcp_servers.{name}={{" + fields + "}"])
    overrides.extend(spec.argv)
    if backend == "protocol":
        return ["codex", "app-server", *overrides]
    if instructions:
        overrides.extend(
            ["-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False)]
        )
    if effort:
        overrides.extend(["-c", "model_reasoning_effort=" + json.dumps(effort)])
    if remote:
        # Discovery roots are scoped to one app-server process. The CLI and
        # TUI connect only to this worker's server, never the default socket.
        address = "unix://" + str(Path(spec.workspace.name) / "rpc.sock")
        if mode in permissions.CODEX_SANDBOX:
            # Remote clients cannot set approval flags. Configure their private server.
            policy = "on-request" if mode == "auto" else "never"
            overrides.extend(
                [
                    "-c",
                    f'approval_policy="{policy}"',
                    "-c",
                    f'sandbox_mode="{permissions.CODEX_SANDBOX[mode]}"',
                ]
            )
            if mode == "auto":
                overrides.extend(["-c", 'approvals_reviewer="auto_review"'])
        if directories and mode != "bypass":
            overrides.extend(
                [
                    "-c",
                    "sandbox_workspace_write.writable_roots="
                    + json.dumps(directories, ensure_ascii=False),
                ]
            )
        spec.codex_server = ["codex", "app-server", "--listen", address, *overrides]
        argv = ["codex", "--remote", address]
        if backend == "exec":
            argv.extend(["exec", "--json"])
            if effort:
                # Remote resume otherwise keeps the thread's previous effort.
                argv.extend(["--effort", effort])
    else:
        argv = ["codex", *overrides]
        if mode == "workspace":
            # Some exec versions ignore the top-level --ask-for-approval flag.
            argv.extend(["-c", 'approval_policy="never"', "--sandbox", "workspace-write"])
        elif mode == "bypass":
            argv.append("--dangerously-bypass-approvals-and-sandbox")
        argv.extend(["exec", "--json"])
        if mode == "auto":
            argv.append("--approve-for-me")
        for directory in directories:
            argv.extend(["--add-dir", directory])
    if session.get("ephemeral"):
        argv.append("--ephemeral")
    if session["model"]:
        argv.extend(["--model", session["model"]])
    if schema_path:
        argv.extend(["--output-schema", str(schema_path)])
    if session["native_id"]:
        argv.extend(["resume", session["native_id"]])
    if backend == "exec":
        argv.append("-")
    return argv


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


async def reap(proc):
    """Finish process cleanup even when the turn deadline expires during it."""
    cleanup = asyncio.create_task(terminate(proc))
    try:
        await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        await cleanup
        raise


async def collect_stderr(stream, tail, observe=None):
    while chunk := await stream.read(4096):
        tail.extend(chunk)
        if observe:
            observe(tail)
        del tail[:-2048]


class ProviderEOF(PortError):
    """The provider closed stdout while we were waiting for another event."""


async def receive(proc):
    """Read one JSON object, tolerating bounded diagnostic chatter between events."""
    skipped_lines = skipped_bytes = 0
    while line := await proc.stdout.readline():
        try:
            data = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            # A damaged event could carry a tool call, failure or usage. Never
            # skip it or try to extract a JSON substring from a log message.
            if line.removeprefix(BOM_UTF8).lstrip().startswith(b"{"):
                raise PortError("Malformed JSON object on provider stdout") from None
            # Banners and warnings can contain credentials. Discard them here,
            # before they reach the journal, the error message or the caller.
            skipped_lines += 1
            skipped_bytes += len(line)
            if skipped_lines > 256 or skipped_bytes > 256 * 1024:
                raise PortError("Too much non-JSON output on provider stdout") from None
            continue
        if not isinstance(data, dict):
            raise PortError("Expected a JSON object from provider")
        return data
    raise ProviderEOF("Provider exited without completing the turn")


async def write(proc, data):
    proc.stdin.write(frame(data))
    await proc.stdin.drain()


async def send_text(proc, prompt):
    proc.stdin.write(prompt.encode())
    await proc.stdin.drain()
    proc.stdin.close()


async def claude_events(proc, channel, emit):
    """A steer may join a tool loop or start a continuation after the first result."""
    held = None
    deadline = 0
    loop = asyncio.get_running_loop()
    while True:
        if held is None:
            event = await receive(proc)
        else:
            # Give an already submitted message time to start. An older CLI
            # might never acknowledge it. Retire that process before reuse.
            try:
                event = await asyncio.wait_for(receive(proc), deadline - loop.time())
            except (asyncio.TimeoutError, ProviderEOF):
                channel.close()
                yield held
                return
        kind = event.get("type")
        emit.events.claude(event)
        if kind == "result":
            for denial in event.get("permission_denials", []):
                emit("denied", denial.get("tool_name", "unknown"))
        if channel:
            if channel.claude_event(event) or (kind == "system" and event.get("subtype") == "init"):
                held = None
            if kind == "result":
                if (
                    channel.pending
                    and event.get("subtype") == "success"
                    and not event.get("is_error")
                ):
                    held = event
                    deadline = loop.time() + 1
                    continue
                channel.close()
        yield event


async def claude(
    proc,
    prompt,
    emit,
    streaming,
    structured=False,
    compact=False,
    channel=None,
    permission_mode="auto",
):
    if streaming:
        await write(proc, claude_input(prompt))
    else:
        await send_text(proc, prompt)
    measurement = model = native_id = message_id = None
    confirmed = False
    async for event in claude_events(proc, channel, emit):
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            emit("native", event["session_id"])
            if channel:
                channel.open(proc)
            emit("permission", permissions.claude(event.get("permissionMode"), permission_mode))
            native_id = event["session_id"]
            model = event.get("model")
        elif (
            kind == "system"
            and event.get("subtype") == "compact_boundary"
            and not event.get("parent_tool_use_id")
        ):
            metadata = event.get("compact_metadata") or {}
            manual = metadata.get("trigger") in (None, "manual")
            confirmed |= manual
            measurement = context.snapshot(metadata.get("post_tokens"), None, "compaction")
            emit("context", measurement)
            emit("compacted", "manual" if manual else "automatic")
        elif kind == "assistant":
            if not event.get("parent_tool_use_id"):
                message = event["message"]
                model = message.get("model") or model
                report = event.get("context_usage")
                if (
                    isinstance(report, dict)
                    and context.count(report.get("total_tokens")) is not None
                ):
                    measurement = context.snapshot(
                        report["total_tokens"], report.get("raw_max_tokens"), "claude_context"
                    )
                elif usage := context.claude(message.get("usage")):
                    measurement = usage
                    message_id = event.get("uuid")
                if measurement:
                    emit("context", measurement)
            for block in event["message"]["content"]:
                if block["type"] == "text":
                    emit("message", block["text"], parent=event.get("parent_tool_use_id"))
                elif block["type"] == "tool_use":
                    emit("tool", block["name"])
        elif kind == "result":
            # The streamed assistant block can carry the initial output count.
            # Prefer the finalized record for that exact message when available.
            if measurement and not measurement["window_tokens"]:
                if measurement["source"] == "claude_usage" and message_id:
                    finalized = await asyncio.to_thread(
                        context.lookup, "claude", native_id, message_id
                    )
                    measurement = finalized or measurement
                # Only use modelUsage for the window. Its token totals can span
                # several calls or turns and include subagents.
                models = event.get("modelUsage")
                if isinstance(models, dict):
                    details = models.get(model)
                    if not model and len(models) == 1:
                        details = next(iter(models.values()))
                    if isinstance(details, dict) and context.count(details.get("contextWindow")):
                        measurement = context.snapshot(
                            measurement["used_tokens"],
                            details["contextWindow"],
                            measurement["source"],
                            at=measurement["observed_at"],
                        )
                emit("context", measurement)
            if event.get("is_error") or event.get("subtype") != "success":
                raise PortError(event.get("result") or str(event.get("errors") or event["subtype"]))
            if compact:
                if not confirmed:
                    raise PortError(event.get("result") or "Claude did not confirm compaction")
                return "Context compacted"
            if structured and "structured_output" in event:
                answer = json.dumps(event["structured_output"], ensure_ascii=False, allow_nan=False)
                emit("message", answer)
                return answer
            return event.get("result", "")


async def codex_exec(proc, prompt, emit, permission_mode):
    await send_text(proc, prompt)
    answer = ""
    while True:
        event = await receive(proc)
        emit.events.codex(event)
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
                if item["type"] == "command_execution":
                    permissions.check_command(item, permission_mode, emit)
        elif kind == "turn.failed":
            raise PortError((event.get("error") or {}).get("message") or "Codex turn failed")
        elif kind == "turn.completed":
            return answer


class Codex:
    """Small sequential app-server client. Server requests can interleave with responses."""

    def __init__(self, proc, socket=None, *, skill_roots=()):
        self.proc = proc
        self.socket = socket
        self.skill_roots = skill_roots
        self.thread = None
        self.serial = 0
        self.early = deque()
        self.default_effort = None
        self.overridden = False

    async def send(self, message):
        if self.socket:
            await self.socket.send(json.dumps(message))
        else:
            await write(self.proc, message)

    async def read(self):
        while True:
            msg = json.loads(await self.socket.recv()) if self.socket else await receive(self.proc)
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
            await self.send({"id": msg["id"], **reply})

    async def request(self, method, params):
        self.serial += 1
        await self.send({"id": self.serial, "method": method, "params": params})
        while True:
            msg = await self.read()
            if msg.get("id") != self.serial:
                # A fast turn can produce events before the start response.
                if method in ("turn/start", "thread/compact/start") and msg.get("method") in (
                    "turn/started",
                    *CODEX_METHODS,
                    "turn/completed",
                ):
                    self.early.append(msg)
                continue
            if "error" in msg:
                raise PortError(msg["error"]["message"])
            return msg["result"]

    async def initialize(self):
        await self.request(
            "initialize",
            {
                "clientInfo": {"name": "agport", "version": __version__, "title": "agent-port"},
            },
        )
        await self.send({"method": "initialized"})
        if self.skill_roots:
            try:
                await self.request("skills/extraRoots/set", {"extraRoots": self.skill_roots})
            except PortError as exc:
                raise PortError(
                    f"Codex could not register native skills: {exc}. "
                    "Upgrade Codex or create a session with --skill-mode mcp."
                ) from exc

    async def config(self, session):
        # Overrides replace the existing field. Keep the effective settings,
        # including project layers, when appending instructions or directories.
        result = await self.request("config/read", {"cwd": session["cwd"]})
        return result["config"]

    async def latest_thread(self, cwd):
        # thread/resume needs an ID. The default thread/list sources omit exec.
        sources = ["cli", "vscode", "exec", "appServer"]
        result = await self.request(
            "thread/list",
            {
                "cwd": cwd,
                "sourceKinds": sources,
                "currentAccountOnly": True,
                "archived": False,
                "sortKey": "updated_at",
                "sortDirection": "desc",
                "limit": 1,
            },
        )
        rows = result.get("data") if isinstance(result, dict) else None
        if rows == [] and not result.get("nextCursor"):
            return None
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise PortError("Invalid Codex thread/list response")
        thread = rows[0]
        native_id = thread.get("id")
        if (
            thread.get("cwd") != cwd
            or thread.get("source") not in sources
            or thread.get("ephemeral")
            or not isinstance(native_id, str)
            or not native_id.strip()
        ):
            raise PortError("Codex returned an ineligible thread for --continue")
        return native_id

    async def start(self, session):
        await self.initialize()
        params = {"cwd": session["cwd"]}
        mode = session.get("permission_mode")
        if mode in permissions.CODEX_SANDBOX:
            params.update(
                sandbox=permissions.CODEX_SANDBOX[mode],
                approvalPolicy="on-request" if mode == "auto" else "never",
            )
            if mode == "auto":
                params["approvalsReviewer"] = "auto_review"
        if session["model"]:
            params["model"] = session["model"]
        directories = session.get("add_dirs") if mode != "bypass" else None
        if session.get("instructions") or directories:
            existing = await self.config(session)
        if instructions := session.get("instructions"):
            params["developerInstructions"] = append_instructions(existing, instructions)
        config = {}
        if session.get("effort"):
            config["model_reasoning_effort"] = session["effort"]
        if directories:
            sandbox = existing.get("sandbox_workspace_write") or {}
            roots = (sandbox.get("writable_roots") or []) + directories
            config["sandbox_workspace_write"] = {"writable_roots": list(dict.fromkeys(roots))}
        if config:
            params["config"] = config
        native_id = session["native_id"]
        if session.get("continue_session"):
            native_id = await self.latest_thread(session["cwd"])
            self.emit.accounting.resumed = native_id is not None
        if native_id:
            params["threadId"] = native_id
            reply = await self.request("thread/resume", params)
        else:
            if session.get("ephemeral"):
                params["ephemeral"] = True
            reply = await self.request("thread/start", params)
        thread = reply["thread"]["id"]
        if native_id and thread != native_id:
            raise PortError("Codex returned a different thread ID on resume")
        self.emit("native", thread)
        evidence = permissions.codex(
            reply.get("approvalPolicy"), reply.get("approvalsReviewer"), reply.get("sandbox"), mode
        )
        self.emit("permission", evidence)
        if mode in ("workspace", "bypass") and (
            not evidence or evidence.get("permission_fallback")
        ):
            raise PortError(f"Codex did not confirm {mode} permissions. No prompt sent.")
        self.model = session["model"] or reply.get("model")
        self.default_effort = session.get("effort") or reply.get("reasoningEffort")
        if directories:
            roots = reply.get("sandbox", {}).get("writableRoots", [])
            if not set(directories).issubset(roots):
                raise PortError("Codex did not grant the requested additional workspace roots")
        return thread

    async def run(self, session, prompt, emit, channel=None):
        self.emit = emit
        if self.thread is None:
            self.thread = await asyncio.wait_for(self.start(session), 60)
        compact = session.get("operation") == "compact"
        if compact:
            try:
                turn_id = await asyncio.wait_for(self.start_compact(), 60)
            except asyncio.TimeoutError:
                raise PortError(
                    "No Codex compaction start event. Inspect before retrying."
                ) from None
        else:
            turn_id = await self.start_turn(session, prompt)
        try:
            if channel:
                channel.open(self.proc, thread=self.thread, turn_id=turn_id)
            return await self.follow(
                self.thread,
                turn_id,
                compact=compact,
                channel=channel,
                permission_mode=session.get("permission_mode"),
            )
        except (asyncio.CancelledError, BudgetExceeded):
            with suppress(OSError, asyncio.TimeoutError):
                await asyncio.wait_for(
                    write(
                        self.proc,
                        {
                            "id": self.serial + 1,
                            "method": "turn/interrupt",
                            "params": {"threadId": self.thread, "turnId": turn_id},
                        },
                    ),
                    0.5,
                )
            raise

    async def start_compact(self):
        # The RPC acknowledges dispatch with {}. The turn ID arrives via
        # turn/started, which may have preceded the acknowledgement.
        await self.request("thread/compact/start", {"threadId": self.thread})
        while True:
            msg = self.early.popleft() if self.early else await self.read()
            params = msg.get("params", {})
            if params.get("threadId") != self.thread:
                continue
            if msg.get("method") == "turn/started":
                return params["turn"]["id"]
            if msg.get("method") == "turn/completed":
                raise PortError("Codex compaction ended without a matching start event")

    async def start_turn(self, session, prompt):
        params = {
            "threadId": self.thread,
            "input": codex_input(prompt),
        }
        if schema := session.get("output_schema"):
            params["outputSchema"] = schema
        # Codex remembers effort overrides. Restore the original on the next
        # ordinary turn. An implicit default requires a fresh worker (see reusable).
        if override := session.get("turn_effort"):
            if not self.overridden and not session.get("effort"):
                # Resume otherwise inherits the last override even across daemon
                # restarts. Explicitly selecting the original model on resume
                # also restores an unset effort for models with automatic effort.
                if not self.model:
                    raise PortError("Codex did not report the model needed to restore effort")
                defaults = {"model": self.model, "effort": self.default_effort}
                self.emit("effort_default", json.dumps(defaults))
            params["effort"] = override
        elif self.overridden:
            params["effort"] = self.default_effort
        self.overridden = bool(override)
        result = await self.request("turn/start", params)
        return result["turn"]["id"]

    async def follow(self, thread, turn_id, *, compact=False, channel=None, permission_mode=None):
        self.emit.accounting.model = self.model or self.emit.accounting.model
        answer = ""
        confirmed = measured = False
        while True:
            msg = self.early.popleft() if self.early else await self.read()
            if "method" not in msg:
                if channel:
                    channel.codex_response(msg)
                continue
            params = msg.get("params", {})
            if params.get("threadId") != thread:
                continue
            if params.get("turnId") == turn_id and msg["method"] in CODEX_METHODS:
                self.emit.events.codex(msg)
            if (
                msg.get("method") == "thread/tokenUsage/updated"
                and params.get("turnId") == turn_id
                and (usage := context.codex(params.get("tokenUsage")))
            ):
                self.emit("context", usage)
                measured = True
            if msg["method"] == "item/completed" and params.get("turnId") == turn_id:
                item = params["item"]
                kind = item["type"]
                if kind == "contextCompaction":
                    confirmed = True
                    if not measured:
                        self.emit("context", context.snapshot(None, None, "compaction"))
                    self.emit("compacted", "manual" if compact else "automatic")
                elif kind == "agentMessage":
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
                    if kind == "commandExecution":
                        permissions.check_command(item, permission_mode, self.emit)
            if msg["method"] == "turn/completed" and params["turn"]["id"] == turn_id:
                turn = params["turn"]
                if not self.emit.accounting.cumulative:
                    self.emit.accounting.codex(turn.get("usage"))
                if turn["status"] != "completed":
                    raise PortError((turn.get("error") or {}).get("message") or turn["status"])
                if compact:
                    if not confirmed:
                        raise PortError("Codex did not confirm compaction")
                    return "Context compacted"
                return answer


def append_instructions(config, text):
    previous = config.get("developer_instructions")
    return (previous + "\n\n" if previous else "") + text


def codex_stdio(session):
    """Use a one-shot stdio server for operations exec cannot express."""
    if session["provider"] != "codex":
        return False
    if session["backend"] == "protocol" or session.get("operation") == "compact":
        return True
    if session["backend"] != "exec":
        return False
    # Exec reports conversation totals. Foreground resumes have no stored
    # baseline, so use the app-server's per-call usage even without a cap.
    resuming = session.get("continue_session") or session.get("native_id")
    if resuming and not session.get("id"):
        return True
    if not session_skills.native(session):
        return False
    # Remote exec rejects schemas.
    if session.get("output_schema"):
        return True
    # Only thread/start and thread/resume can capture and restore an implicit
    # (possibly null) default after an override.
    return not session.get("effort") and ("turn_effort" in session or "effort" in session)


async def codex_cli_settings(session, endpoint):
    """CLI and PTY launches also need the effective Codex configuration."""
    proc = await asyncio.create_subprocess_exec(
        "codex",
        "app-server",
        *endpoint.args,
        env=endpoint.env,
        cwd=session["cwd"],
        start_new_session=True,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        limit=MAX_FRAME,
    )
    try:
        client = Codex(proc)
        client.emit = lambda *_: None
        await client.initialize()
        existing = await client.config(session)
        settings = {}
        if instructions := session.get("instructions"):
            settings["instructions"] = append_instructions(existing, instructions)
        if (session["backend"] == "pty" or session_skills.native(session)) and session.get(
            "add_dirs"
        ):
            sandbox = existing.get("sandbox_workspace_write") or {}
            roots = (sandbox.get("writable_roots") or []) + session["add_dirs"]
            settings["add_dirs"] = list(dict.fromkeys(roots))
        return {**session, **settings}
    finally:
        await reap(proc)


class Worker:
    """A session's live process. The journal owns the durable resume ID."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.proc = None
        self.stderr = None
        self.tail = bytearray()
        self.codex = None
        self.codex_server = None
        self.terminal = None
        self.effort = None
        self.schema_dir = None
        self.workspace = None
        self.totals = {}
        self.permission_denied = False
        self.permission = None
        self.steering = None

    def reusable(self, session, endpoint):
        if self.pid is None or endpoint != self.endpoint:
            return False
        if self.codex_server and self.codex_server.returncode is not None:
            return False
        if (
            session.get("operation") == "compact"
            and session.get("output_schema")
            and session["provider"] == "claude"
        ):
            return False
        # When Codex has no explicit default, resume to let the provider choose
        # again. Guessing a level from model/list can change the model's behavior.
        if self.codex and self.codex.overridden and self.codex.default_effort is None:
            return "turn_effort" in session
        # Claude and Antigravity take effort at launch. Resume in a
        # fresh process when a turn override changes, or returns to the default.
        return not ADAPTERS[session["provider"]].launch_effort or self.effort == session.get(
            "turn_effort", session.get("effort")
        )

    @property
    def pid(self):
        if self.proc and self.proc.returncode is None:
            return self.proc.pid
        return None

    async def start_codex_server(self, spec):
        """Set process-local discovery roots before exec or the TUI starts a thread."""
        from websockets.asyncio.client import unix_connect
        from websockets.exceptions import WebSocketException

        if self.terminal:
            spec.codex_server.extend(self.terminal.codex_notify())
        self.codex_server = await asyncio.create_subprocess_exec(
            *spec.codex_server,
            cwd=spec.cwd,
            env=spec.env,
            start_new_session=True,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        path = Path(spec.workspace.name) / "rpc.sock"
        while not path.exists():
            if self.codex_server.returncode is not None:
                raise PortError(
                    "Codex app server exited before opening its private socket. "
                    "Check that Codex supports a private Unix socket."
                )
            await asyncio.sleep(0.02)
        try:
            async with unix_connect(str(path), uri="ws://localhost", close_timeout=1) as socket:
                client = Codex(self.codex_server, socket, skill_roots=spec.codex_skill_roots)
                client.emit = lambda *_: None
                await client.initialize()
        except (OSError, WebSocketException) as exc:
            raise PortError(f"Cannot configure the private Codex app server: {exc}") from exc

    async def start(self, session, prompt):
        if codex_stdio(session):
            session = {**session, "backend": "protocol"}
        if session.get("operation") == "compact":
            session = session.copy()
            session.pop("output_schema", None)
        self.effort = session.get("turn_effort", session.get("effort"))
        schema_path = None
        if session["provider"] == "codex" and session["backend"] != "protocol":
            if session.get("instructions") or (
                (session["backend"] == "pty" or session_skills.native(session))
                and session.get("add_dirs")
            ):
                session = await asyncio.wait_for(codex_cli_settings(session, self.endpoint), 15)
            if schema := session.get("output_schema"):
                self.schema_dir = tempfile.TemporaryDirectory(
                    dir=home() if session.get("id") else None, prefix="schema-"
                )
                schema_path = Path(self.schema_dir.name) / "schema.json"
                schema_path.write_text(json.dumps(schema), encoding="utf-8")
        kwargs = {"schema_path": schema_path, "endpoint": self.endpoint, "prompt": prompt}
        if session_skills.native(session):
            spec = await asyncio.to_thread(launch, session, **kwargs)
        else:
            spec = launch(session, **kwargs)
        self.workspace = spec.workspace
        if session["backend"] == "pty":
            from .terminal import Terminal

            self.terminal = Terminal()
        if spec.codex_server:
            try:
                await asyncio.wait_for(self.start_codex_server(spec), 15)
            except asyncio.TimeoutError:
                raise PortError("Timed out configuring the private Codex app server") from None
        if self.terminal:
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
        adapter = ADAPTERS[session["provider"]]
        self.stderr = asyncio.create_task(
            collect_stderr(
                self.proc.stderr, self.tail, lambda data: adapter.observe_stderr(self, data)
            )
        )
        if session["provider"] == "codex" and session["backend"] == "protocol":
            self.codex = Codex(self.proc, skill_roots=spec.codex_skill_roots)

    async def run(self, session, prompt, emit, channel=None):
        self.steering = channel
        first = self.proc is None
        self.tail.clear()
        self.permission_denied = False
        if first:
            await self.start(session, prompt)
        try:
            if self.terminal:
                return await self.terminal.turn(
                    self.proc, prompt, emit, first=first, channel=channel
                )
            return await ADAPTERS[session["provider"]].turn(self, session, prompt, emit)
        except (PortError, BrokenPipeError, ConnectionResetError) as e:
            if (
                session["provider"] == "codex"
                and session.get("permission_mode") != "bypass"
                and (
                    error := permissions.sandbox_error(f"{e}\n{self.tail.decode(errors='replace')}")
                )
            ):
                raise PortError(error) from None
            if self.tail and self.proc.stdout and self.proc.stdout.at_eof():
                tail = self.tail
                if session["provider"] == "agy" and self.permission:
                    tail = permissions.AGY_FALLBACK.sub(b"", tail)
                if tail.strip():
                    raise PortError(f"{e}: {tail.decode(errors='replace').strip()}") from e
            raise
        finally:
            if self.codex:
                # The persistent transport must not keep per-turn tool state alive.
                self.codex.emit = None
            if channel:
                channel.close()
                self.steering = None

    async def close(self):
        # Even cancellation during normal cleanup must reap the process group.
        if self.schema_dir:
            self.schema_dir.cleanup()
        if self.terminal:
            self.terminal.close()
        try:
            try:
                if self.proc:
                    await reap(self.proc)
            finally:
                if self.codex_server:
                    await reap(self.codex_server)
        finally:
            if self.workspace:
                self.workspace.cleanup()
            if self.stderr:
                self.stderr.cancel()
                await asyncio.gather(self.stderr, return_exceptions=True)
