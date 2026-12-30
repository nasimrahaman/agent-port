"""Antigravity CLI 1.6 launch and headless NDJSON events."""

import asyncio
import json
import math
import re
import tempfile
from pathlib import Path

from . import context, session_skills
from .common import PortError, ProviderInterrupted, home
from .config import private_file
from .providers import receive, write, write_config

TOOL_PERMISSIONS = ("request-review", "strict", "proceed-in-sandbox", "always-proceed")
COUNTERS = ("input_tokens", "output_tokens", "thinking_tokens", "cache_read_tokens", "total_tokens")
DENIAL = re.compile(
    r"auto[- ]denied|soft[- ]denied|permission (?:denied|check failed)|denied permission|headless mode cannot prompt",
    re.IGNORECASE,
)


def servers(path, named=()):
    if not path:
        return {}
    if not isinstance(path, str) or not Path(path).is_absolute() or "\0" in path:
        raise PortError("Expected an absolute MCP config path")
    try:
        config = json.loads(private_file(path) or "")
    except (ValueError, RecursionError):
        raise PortError("Missing or invalid MCP config JSON") from None
    if (
        not isinstance(config, dict)
        or set(config) != {"mcpServers"}
        or not isinstance(config["mcpServers"], dict)
    ):
        raise PortError("Expected a JSON object with mcpServers")
    for name, spec in config["mcpServers"].items():
        if isinstance(named, (list, tuple)) and name in named:
            raise PortError("Duplicate MCP server in --mcp-config and --mcp")
        if name.lower() == "agp" or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name):
            raise PortError("Invalid MCP server name or reserved name agp")
        if not isinstance(spec, dict) or not any(
            isinstance(spec.get(k), str) and spec[k] for k in ("command", "serverUrl", "url")
        ):
            raise PortError("MCP server requires a command or URL")
    return config["mcpServers"]


def validate(options, parent):
    if options.get("tool_permission", "request-review") not in TOOL_PERMISSIONS:
        raise PortError("Invalid agy tool_permission")
    if "sandbox" in options and type(options["sandbox"]) is not bool:
        raise PortError("sandbox must be a boolean")
    for key in ("approved_tools", "allowed_tools", "disallowed_tools"):
        rules = options.get(key, [])
        if not isinstance(rules, list) or not all(
            isinstance(s, str) and s.isprintable() and 0 < len(s) <= 1024 for s in rules
        ):
            raise PortError(f"{key} must contain permission rules")
    if parent:
        for key in (
            "sandbox",
            "tool_permission",
            "approved_tools",
            "allowed_tools",
            "disallowed_tools",
            "mcp_config",
        ):
            if key in options and options[key] != parent.get(key):
                raise PortError("Children inherit Antigravity permissions and MCP config")
            if key in parent:
                options[key] = parent[key]
    if "mcp_config" in options:
        servers(options["mcp_config"], options.get("mcp") or ())


def command(session, spec, server, hint, effort, prompt):
    argv = ["agy", "--no-server"]
    if session["backend"] != "pty":
        if not session_skills.native(session):
            argv.append("--disable-slash-commands")
        argv.extend(["--output-format", "stream-json"])
        if session["backend"] == "protocol":
            argv.extend(["--input-format", "stream-json"])
        else:
            if not prompt:
                raise PortError("agy exec requires a prompt")
            argv.extend(["-p", prompt])
    if session.get("continue_session"):
        argv.append("--continue")
    for flag, value in (
        ("--conversation", session["native_id"]),
        ("--model", session["model"]),
        ("--effort", effort),
    ):
        if value:
            argv.extend([flag, value])
    if schema := session.get("output_schema"):
        argv.extend(["--json-schema", json.dumps(schema, ensure_ascii=False)])
    settings = json.loads(spec.argv[1]) if spec.argv else {}
    mode = session.get("permission_mode")
    if mode == "bypass":
        argv.append("--dangerously-skip-permissions")
        if session["backend"] == "pty":
            # The interactive CLI checks project trust before tool permissions.
            # Limit this launch override to the selected working directory.
            settings["trustedWorkspaces"] = [session["cwd"]]
    elif mode and mode != "default":
        argv.extend(["--mode", "accept-edits" if mode == "workspace" else mode])
    if session.get("sandbox"):
        argv.append("--sandbox")
    if permission := session.get("tool_permission"):
        settings["toolPermission"] = permission
    allow = [f"mcp({name}/*)" for name in spec.approved]
    allow.extend(f"mcp({name}/{t})" for name, tools in spec.approved_tools.items() for t in tools)
    allow.extend(session.get("approved_tools", session.get("allowed_tools", [])))
    settings["permissions"] = {"allow": allow}
    # agy can prompt for a guessed tool before consulting the server's catalog.
    # Apply explicit denies locally as well as at the relay.
    deny = [f"mcp({name}/{t})" for name, tools in spec.denied_tools.items() for t in tools]
    deny.extend(session.get("disallowed_tools", []))
    if deny:
        settings["permissions"]["deny"] = deny
    argv.extend(["--settings", json.dumps(settings, ensure_ascii=False)])
    for path in session.get("add_dirs", []):
        argv.extend(["--add-dir", path])

    # In 1.6 --settings rejects mcpServers. An extra workspace loads the
    # documented .agents files without touching the user's repo or home.
    extra = servers(session.get("mcp_config"), session.get("mcp", ()))
    configured = {**extra, **spec.servers}
    if server:
        configured["agp"] = server
    instructions = "\n\n".join(filter(None, (hint, session.get("instructions"))))
    if not (
        configured or instructions or session_skills.native(session) or session["backend"] == "pty"
    ):
        return argv
    if not spec.workspace:
        spec.workspace = tempfile.TemporaryDirectory(
            dir=home() if session.get("id") else None, prefix="agy-"
        )
    config = Path(spec.workspace.name) / ".agents"
    (config / "rules").mkdir(parents=True)
    if session_skills.native(session):
        session_skills.stage(session["skills"], config / "skills")
    if configured:
        write_config(config / "mcp_config.json", {"mcpServers": configured})
    if instructions:
        (config / "rules" / "agent-port.md").write_text(
            "---\ntrigger: always_on\n---\n" + instructions,
            encoding="utf-8",
        )
    argv.extend(["--add-dir", spec.workspace.name])
    return argv


def delta(previous, result, steps, resumed):
    """Antigravity counts across the conversation, including process restarts."""
    usage = result.get("usage") or {}
    current = {key: usage[key] for key in COUNTERS if context.count(usage.get(key)) is not None}
    if context.count(result.get("num_turns")) is not None:
        current["num_turns"] = result["num_turns"]
    duration = result.get("duration_seconds")
    if type(duration) in (float, int) and math.isfinite(duration) and duration >= 0:
        current["duration_seconds"] = duration
    difference = {
        k: v - previous.get(k, 0) if v >= previous.get(k, 0) else v for k, v in current.items()
    }
    if resumed and (not previous or difference.get("num_turns", 1) > 1):
        # A first adopted turn, or an interruption without a result, has
        # no trustworthy baseline. Count just the model calls we observed.
        difference = {
            key: sum(values)
            for key in COUNTERS
            if (values := [s[key] for s in steps.values() if context.count(s.get(key)) is not None])
        }
        difference["num_turns"] = 1
    previous.update(current)
    return difference


def measurement(usage):
    if not isinstance(usage, dict) or context.count(usage.get("input_tokens")) is None:
        return None
    used = sum(
        context.count(usage.get(k)) or 0
        for k in ("input_tokens", "cache_read_tokens", "output_tokens")
    )
    return context.snapshot(used, None, "agy_usage")


async def turn(worker, session, prompt, emit):
    proc = worker.proc
    streaming = session["backend"] == "protocol"
    if streaming:
        await write(proc, {"event": "user", "message": {"content": prompt}})
    else:
        proc.stdin.close()
    conversation = None
    seen = set()
    step_usage = {}
    parts = []
    last_message = None
    size = 0
    denied = False
    while True:
        event = await receive(proc)
        kind = event.get("event")
        if kind not in ("init", "step_update", "result"):
            continue
        data = event.get(kind) or {}
        emit.events.agy(kind, data)
        native = data.get("conversation_id") or event.get("conversation_id")
        if native and conversation != native:
            emit("native", native)
            conversation = native
        if kind == "init":
            emit("permission", worker.permission)
            # Never persist tool definitions, only their names.
            info = {
                k: data[k]
                for k in ("model", "permission_mode", "cwd")
                if isinstance(data.get(k), str)
            }
            info["tools"] = [t for t in data.get("tools", []) if isinstance(t, str)][:256]
            emit("init", json.dumps(info))
        elif kind == "step_update":
            step = data.get("step_index")
            if data.get("step_type") == "agent_response":
                if text := data.get("text_delta"):
                    size += len(text)
                    if size > 500000:
                        raise PortError("Oversized Antigravity response")
                    parts.append(text)
                if data.get("state") == "DONE":
                    if isinstance(data.get("usage"), dict):
                        step_usage[step] = data["usage"]
                    if snapshot := measurement(data.get("usage")):
                        emit("context", snapshot)
                    if parts:
                        last_message = "".join(parts)
                        emit("message", last_message)
                        parts.clear()
                        size = 0
            elif data.get("step_type") == "tool":
                tool = data.get("tool_info") or {}
                name = tool.get("name") or data.get("tool_name") or "unknown"
                if step not in seen:
                    emit("tool", name)
                    seen.add(step)
                if data.get("state") in ("DONE", "ERROR", "FAILED"):
                    # Preserve the metadata-only completion in the summary.
                    emit(
                        "tool_output",
                        json.dumps(
                            {
                                "step_index": step,
                                "name": name,
                                "is_error": bool(tool.get("error")) or data["state"] != "DONE",
                                "subagent": bool(data.get("subagent_info")),
                            }
                        ),
                    )
                if DENIAL.search(str(tool.get("error") or "")):
                    emit("denied", name)
                    denied = True
        else:
            status = data.get("status")
            if status in ("WAITING", "RUNNING"):
                continue
            # --continue can start fresh. Only a confirmed first turn has
            # conversation totals that we can use without a previous baseline.
            if session.get("continue_session") and context.count(data.get("num_turns")) == 1:
                emit.accounting.resumed = False
            if usage := delta(worker.totals, data, step_usage, emit.accounting.resumed):
                emit("usage", json.dumps({**usage, "cumulative": worker.totals}))
            # stderr and stdout are separate pipes. The notice can be the
            # only evidence of a denial, even when the process exits zero.
            if not streaming:
                await proc.wait()
                await worker.stderr
            else:
                await asyncio.sleep(0.01)
            if not denied and worker.permission_denied:
                emit("denied", "Antigravity denied a headless tool request")
                denied = True
            if status in ("CANCELED", "CANCELLED", "INTERRUPTED"):
                raise ProviderInterrupted("Antigravity turn interrupted")
            if denied:
                raise PortError("Antigravity denied a tool request. Check the denied events.")
            if status != "SUCCESS" or data.get("error") or (not streaming and proc.returncode):
                raise PortError(str(data.get("error") or f"Antigravity result: {status}"))
            if not conversation and not session["native_id"]:
                raise PortError("Antigravity returned no conversation ID")
            answer = data.get("response") or "".join(parts) or last_message or ""
            if session.get("output_schema") and "structured_output" in data:
                answer = json.dumps(data["structured_output"], ensure_ascii=False, allow_nan=False)
            if not seen and not answer:
                raise PortError("Antigravity returned no answer")
            if parts or last_message is None:
                emit("message", answer)
            return answer
