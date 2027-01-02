"""Small stdio MCP tools server shared by external and nested supervisors."""

import argparse
import json
import os
import sys

from . import __version__
from .adapters import ADAPTERS, BACKENDS
from .client import Client
from .common import LONG_POLL, OVERVIEW_BYTES, PROVIDERS, REPORT_STATES, PortError
from .prime import TOPICS, guide
from .session_skills import MODES as SKILL_MODES

VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
TEXT = {"type": "string"}
BOOL = {"type": "boolean"}
NUMBER = {"type": "integer", "minimum": 0}
SESSION = {"type": "string", "description": "Session ID or name"}
MCP_SERVERS = {
    "type": "array",
    "items": TEXT,
    "description": "Registered MCP server names to assign. See list_mcp. Omit for none.",
}
MCP_CONTROLS = {
    "strict_mcp": {**BOOL, "description": "Ignore ambient MCP configuration (Claude only)."},
    "allowed_mcp_tools": {
        "type": "array",
        "items": TEXT,
        "minItems": 1,
        "description": "Restrict listed servers to these exact SERVER.TOOL names.",
    },
    "denied_mcp_tools": {
        "type": "array",
        "items": TEXT,
        "minItems": 1,
        "description": "Hide and block exact SERVER.TOOL names.",
    },
}
SKILLS = {
    "type": "array",
    "items": TEXT,
    "description": "Skill directories or SKILL.md paths. Plain Markdown uses the directory name and first paragraph.",
}
SKILL_MODE = {
    **TEXT,
    "enum": list(SKILL_MODES),
    "description": "Use native discovery (default) or the AGP MCP reader for assigned skills.",
}
BACKEND = {**TEXT, "enum": list(BACKENDS), "description": "See providers for supported modes"}
PERMISSION_MODE = {
    **TEXT,
    "description": "Omit for auto review. Use default for provider settings, workspace for local edits or bypass only on isolated hosts with daemon opt-in. See providers for supported modes.",
}
TOOLS = {
    "list_mcp": ("List registered MCP server names, transports and approvals.", [], {}),
    "providers": (
        "List providers and backends. Set check=true to check CLI versions and login or key presence without inference.",
        [],
        {"check": BOOL},
    ),
    "prime": (
        "Read the agent-port operating guide. Omit topic for a quick start.",
        [],
        {"topic": {**TEXT, "enum": list(TOPICS)}},
    ),
    "new": (
        "Start a session. Supply prompt to begin immediately. Returns session ID and turn.",
        ["provider"],
        {
            "provider": {"type": "string", "enum": list(PROVIDERS)},
            "backend": BACKEND,
            "prompt": TEXT,
            "name": TEXT,
            "model": TEXT,
            "endpoint": {
                **TEXT,
                "description": "Named provider profile. Children inherit or use a granted profile.",
            },
            "allow_endpoints": {
                "type": "array",
                "items": TEXT,
                "description": "Grant children [provider:]name profiles.",
            },
            "effort": {**TEXT, "description": "Default effort. See providers for backend support."},
            "instructions": {
                **TEXT,
                "description": "Persistent instructions appended for this session",
            },
            "skills": SKILLS,
            "mcp": MCP_SERVERS,
            **MCP_CONTROLS,
            "output_schema": {
                "type": "object",
                "description": "JSON Schema for each answer (object, exec or protocol)",
            },
            "max_runtime": {
                "type": "number",
                "exclusiveMinimum": 0,
                "description": "Interrupt each turn after this many seconds",
            },
            "max_tokens": {
                "type": "integer",
                "minimum": 1,
                "description": "Token limit per turn. See budget_enforcement in providers.",
            },
            "max_cost_usd": {
                "type": "number",
                "exclusiveMinimum": 0,
                "description": "Claude cost limit in USD per turn.",
            },
            "max_session_tokens": {
                "type": "integer",
                "minimum": 1,
                "description": "Cumulative token limit shared with all descendants.",
            },
            "max_session_cost_usd": {
                "type": "number",
                "exclusiveMinimum": 0,
                "description": "Cumulative Claude USD limit shared with all descendants.",
            },
            "max_children": {
                **NUMBER,
                "description": "Maximum open direct AGP children. Zero disables delegation.",
            },
            "no_agp_tools": {
                **BOOL,
                "description": "Omit the AGP MCP server and delegation instructions. Disables children.",
            },
            "add_dirs": {
                "type": "array",
                "items": TEXT,
                "description": "Extra workspace directories. Children can only reuse parent grants.",
            },
            "worktree": {**BOOL, "description": "Use a separate Git checkout of committed HEAD"},
        },
    ),
    "list": (
        "List visible sessions, including their parent IDs and turn numbers.",
        [],
        {"all": BOOL},
    ),
    "overview": (
        (
            "Summarize managed sessions, attention first. Includes counts, status, progress reports, "
            "prompt and activity previews. Continue with next_offset. Completed means a turn ended."
        ),
        [],
        {
            "attention": {
                **BOOL,
                "description": "Only blockers, input requests, errors, interruptions, permission denials and fallbacks",
            },
            "all": {**BOOL, "description": "Include closed managed sessions"},
            "provider": {**TEXT, "enum": list(PROVIDERS)},
            "cwd": {**TEXT, "description": "Directory and its descendants"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            "offset": NUMBER,
            "max_bytes": {
                "type": "integer",
                "minimum": 1024,
                "maximum": 65536,
                "default": OVERVIEW_BYTES,
            },
        },
    ),
    "report": (
        (
            "Report your own running turn's progress to your supervisor. Say what is blocking you "
            "or what input you need. Execution continues after reporting."
        ),
        ["state", "summary"],
        {"state": {**TEXT, "enum": list(REPORT_STATES)}, "summary": {**TEXT, "maxLength": 500}},
    ),
    "search": (
        "Search visible managed prompts and replies for literal text. Latest hit per session.",
        ["query"],
        {
            "query": TEXT,
            "provider": {**TEXT, "enum": list(PROVIDERS)},
            "cwd": {**TEXT, "description": "Directory and its descendants"},
            "since": {**TEXT, "description": "Duration like 7d or an ISO date"},
            "open": {**BOOL, "description": "Only open sessions"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
        },
    ),
    "show": ("Inspect session state and working directory.", ["session"], {"session": SESSION}),
    "context": (
        "Read latest estimated context usage without starting a turn. Unknown counts are null.",
        ["session"],
        {"session": SESSION},
    ),
    "compact": (
        "Summarize history in an idle managed exec or protocol session. Use wait on the returned turn.",
        ["session"],
        {
            "session": SESSION,
            "instructions": {**TEXT, "description": "Claude only. What to preserve."},
        },
    ),
    "send": (
        "Start if idle, otherwise steer or queue when steering is unavailable. Check action and wait on the returned turn.",
        ["session", "prompt"],
        {
            "session": SESSION,
            "prompt": TEXT,
            "new_turn": {**BOOL, "description": "Require an idle managed session"},
            "turn": {**NUMBER, "description": "Require this active managed turn"},
            "effort": {
                **TEXT,
                "description": "Override for this managed exec or protocol turn only",
            },
        },
    ),
    "steer": (
        "Correct a running managed PTY or Codex/Claude protocol prompt. Check steers on wait for delivery.",
        ["session", "prompt"],
        {"session": SESSION, "prompt": TEXT, "turn": NUMBER},
    ),
    "queue": (
        "Reserve a separate follow-up or start immediately if idle. Pin the returned turn on wait.",
        ["session", "prompt"],
        {"session": SESSION, "prompt": TEXT, "turn": NUMBER, "effort": TEXT},
    ),
    "wait": (
        "Read the answer or status. Poll again if running or queued. Pin turn for stable results.",
        ["session"],
        {
            "session": SESSION,
            "turn": NUMBER,
            "timeout": {**NUMBER, "maximum": LONG_POLL, "default": LONG_POLL},
        },
    ),
    "events": (
        "Read activity after a seq cursor. Advance after to the last seq returned.",
        ["session"],
        {
            "session": SESSION,
            "after": NUMBER,
            "limit": {**NUMBER, "minimum": 1, "maximum": 500},
            "detail": {
                **TEXT,
                "enum": ["summary", "full"],
                "description": "Use full for structured calls, results and usage.",
            },
        },
    ),
    "diff": (
        "Read Git status and tracked changes against HEAD.",
        ["session"],
        {"session": SESSION},
    ),
    "interrupt": (
        "Stop the active turn, optionally including descendants. The session can resume.",
        ["session"],
        {"session": SESSION, "tree": BOOL},
    ),
    "close": (
        "Archive a stopped session after closing its children. Retains files and history.",
        ["session"],
        {"session": SESSION},
    ),
}


NATIVE_TOOLS = {
    "discover": (
        "List open external sessions. Set all for saved conversations.",
        [],
        {"provider": {"type": "string", "enum": list(ADAPTERS)}, "all": BOOL},
    ),
    "inspect": (
        "Read a native session's visible messages. Use cursor as after to continue.",
        ["session"],
        {"session": SESSION, "after": NUMBER, "limit": {**NUMBER, "minimum": 1, "maximum": 500}},
    ),
    "adopt": (
        "Register a saved conversation. Use the returned managed id for send and wait.",
        ["session"],
        {
            "session": SESSION,
            "name": TEXT,
            "backend": BACKEND,
            "permission_mode": PERMISSION_MODE,
            "skills": SKILLS,
            "mcp": MCP_SERVERS,
            **MCP_CONTROLS,
            "skill_mode": SKILL_MODE,
        },
    ),
    "native_send": (
        "Post to an open Claude inbox or start/steer a live Codex turn. Never adopt.",
        ["session", "prompt"],
        {"session": SESSION, "prompt": TEXT},
    ),
    "native_interrupt": (
        "Interrupt the active turn on the existing local Codex daemon.",
        ["session"],
        {"session": SESSION},
    ),
}


def catalog(client, *, native=False, skill_names=(), skill_mode="mcp", mcp_names=()):
    tools = {**TOOLS, **NATIVE_TOOLS} if native and not client.parent else TOOLS
    if client.parent and skill_names and skill_mode == "mcp":
        tools = {
            **tools,
            "read_skill": (
                "Read an assigned SKILL.md or a UTF-8 file relative to its directory.",
                ["name"],
                {"name": {**TEXT, "enum": list(skill_names)}, "path": TEXT},
            ),
        }
    result = []
    for name, (description, required, fields) in tools.items():
        if name == "report" and not client.parent:
            continue
        if name == "list_mcp" and client.parent:
            continue
        if name == "new" and client.parent:
            fields = {k: v for k, v in fields.items() if k not in ("skills", "mcp")}
            if mcp_names:
                fields["mcp"] = {
                    "type": "array",
                    "items": {**TEXT, "enum": list(mcp_names)},
                    "description": "Delegate selected MCP servers by name. Omit for none.",
                }
            else:
                fields.pop("allowed_mcp_tools")
                fields.pop("denied_mcp_tools")
            if skill_names:
                fields["skills"] = {
                    "type": "array",
                    "items": {**TEXT, "enum": list(skill_names)},
                    "description": "Pass selected skills by their original name. Omit for none.",
                }
        if name == "overview" and native and not client.parent:
            description += " Includes open native sessions."
            fields = {**fields, "managed": {**BOOL, "description": "Only managed sessions"}}
        if name == "search" and native and not client.parent:
            description = (
                "Search managed and native prompts and replies for literal text. "
                "Latest hit per session, including saved history."
            )
            fields = {**fields, "managed": {**BOOL, "description": "Only search AGP journals"}}
        if name == "send" and native and not client.parent:
            description = (
                "Send to a managed session or auto-adopt a saved claude:ID, codex:ID or agy:ID. "
                "Managed sends start, steer or queue. Check action, id and turn. Live Codex returns action and turn_id. "
                "Claude inbox posts are unconfirmed. Inspect before retrying."
            )
        if name == "wait" and native and not client.parent:
            description += (
                " For external sessions pass a provider-prefixed ID. Pin Codex with turn_id."
                " Use next for a fresh completion, then continue with the returned after cursor."
            )
            fields = {**fields, "turn_id": TEXT, "next": BOOL, "after": NUMBER}
        if name == "new" and not client.parent:
            fields = {
                **fields,
                "cwd": {"type": "string", "description": "Absolute project directory"},
                "skill_mode": SKILL_MODE,
                "base_url": {
                    **TEXT,
                    "description": "API base URL without credentials. Supply a key reference.",
                },
                "api_key_env": {
                    **TEXT,
                    "description": "Daemon environment variable name, never a key value.",
                },
                "api_key_file": {**TEXT, "description": "Path to a private API key file."},
                "permission_mode": PERMISSION_MODE,
                "sandbox": BOOL,
                "builtin_tools": {
                    "type": "array",
                    "items": TEXT,
                    "description": "Select Claude built-ins without granting approvals. Empty disables all.",
                },
                "approved_tools": {
                    "type": "array",
                    "items": TEXT,
                    "description": "Preapprove Claude built-ins or agy rules without changing the catalog.",
                },
                "allowed_tools": {
                    "type": "array",
                    "items": TEXT,
                    "description": "Select and preapprove Claude built-ins, or preapprove agy rules.",
                },
                "disallowed_tools": {"type": "array", "items": TEXT},
                "tool_permission": TEXT,
                "mcp_config": {
                    **TEXT,
                    "description": "Path to a private Antigravity MCP config file.",
                },
            }
        result.append(
            {
                "name": name,
                "description": description,
                "inputSchema": {
                    "type": "object",
                    "properties": fields,
                    "required": required,
                    "additionalProperties": False,
                },
            }
        )
    return result


def invoke(client, name, args, *, native=False, **skills):
    schema = next(
        (
            tool["inputSchema"]
            for tool in catalog(client, native=native, **skills)
            if tool["name"] == name
        ),
        None,
    )
    if not schema or not isinstance(args, dict) or set(schema["required"]) - args.keys():
        raise PortError("Unknown tool or missing arguments")
    types = {
        "string": (str,),
        "integer": (int,),
        "boolean": (bool,),
        "number": (int, float),
        "object": (dict,),
        "array": (list,),
    }
    for key, value in args.items():
        prop = schema["properties"].get(key)
        if not prop or type(value) not in types[prop["type"]]:
            raise PortError(f"Invalid argument: {key}")
    if name == "prime":
        return guide(mcp=True, **args)
    if name == "providers":
        return client.providers(**args)
    if name == "list_mcp":
        from .mcp_registry import listing

        return listing()
    if name == "new":
        return client.create(**args)
    if name == "adopt":
        return client.adopt(
            args["session"],
            name=args.get("name"),
            permission_mode=args.get("permission_mode"),
            backend=args.get("backend"),
            skills=args.get("skills"),
            skill_mode=args.get("skill_mode"),
            mcp=args.get("mcp"),
            **{k: args[k] for k in MCP_CONTROLS if k in args},
        )
    if name == "context":
        if ":" in args["session"] and (not native or client.parent):
            raise PortError("Native context requires an operator running agp mcp --native")
        return client.context(**args)
    if name == "compact":
        return client.compact(**args)
    if name == "steer":
        return client.steer(**args)
    if name == "queue":
        return client.queue(**args)
    if name in ("overview", "search"):
        if not native or client.parent:
            args = {**args, "managed": True}
        return client.overview(**args) if name == "overview" else client.search(**args)
    if name == "send":
        if ":" in args["session"] and (not native or client.parent):
            raise PortError("Sending to native IDs requires an operator running agp mcp --native")
        return client.send(**args)
    if name == "wait":
        if ":" in args["session"]:
            if not native or client.parent:
                raise PortError(
                    "Waiting on native IDs requires an operator running agp mcp --native"
                )
            if "turn" in args:
                raise PortError("Use turn_id for native Codex sessions")
            record = client.call("native_wait", **args)
            record.pop("file_id", None)
            record.pop("busy", None)
            return record
        if {"next", "after", "turn_id"} & args.keys():
            raise PortError("next, after and turn_id require a native reference")
        record = client.call(name, **{"timeout": LONG_POLL, **args})
        record.pop("prompt", None)
        return record
    return client.call(name, **args)


def handle(client, request, *, native=False, **skills):
    method = request.get("method")
    params = request.get("params") or {}
    reply = {"jsonrpc": "2.0", "id": request.get("id")}
    if method == "initialize":
        version = params.get("protocolVersion")
        result = {
            "protocolVersion": version if version in VERSIONS else VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "agent-port", "version": __version__},
        }
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": catalog(client, native=native, **skills)}
    elif method == "tools/call":
        try:
            value = invoke(
                client,
                params.get("name"),
                params.get("arguments", {}),
                native=native,
                **skills,
            )
            text = (
                value
                if params.get("name") in ("prime", "read_skill")
                else json.dumps(value, ensure_ascii=False)
            )
            result = {"content": [{"type": "text", "text": text}]}
        except (PortError, ValueError, TypeError) as e:
            result = {"content": [{"type": "text", "text": str(e)}], "isError": True}
    else:
        return {**reply, "error": {"code": -32601, "message": "Method not found"}}
    return {**reply, "result": result}


def serve(client, *, native=False, skill_names=(), skill_mode="mcp", mcp_names=()):
    for line in sys.stdin.buffer:
        try:
            msg = json.loads(line)
            if not isinstance(msg, dict) or not isinstance(msg.get("params", {}), dict):
                reply = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Invalid request"},
                }
            elif "id" not in msg:
                continue
            else:
                reply = handle(
                    client,
                    msg,
                    native=native,
                    skill_names=skill_names,
                    skill_mode=skill_mode,
                    mcp_names=mcp_names,
                )
        except ValueError:
            reply = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", required=True)
    parser.add_argument("--parent", required=True)
    parser.add_argument("--skill", action="append", default=[])
    parser.add_argument("--mcp", action="append", default=[])
    parser.add_argument("--skill-mode", choices=SKILL_MODES, default="mcp")
    args = parser.parse_args()
    os.environ["AGP_HOME"] = args.home
    os.environ["AGP_PARENT"] = args.parent
    serve(Client(), skill_names=args.skill, skill_mode=args.skill_mode, mcp_names=args.mcp)
