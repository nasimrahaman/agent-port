#!/usr/bin/env python3
"""Offline Antigravity 1.6 double. Use a single conversation across processes."""

import json
import os
import shlex
import subprocess
import sys
import time
import tty
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("1.6.4")
    sys.exit(0)
if args == ["login", "--status"]:
    print("private-login-details")
    sys.exit(int(os.environ.get("AGP_AGY_STATUS", "0")))


def option(flag):
    return args[args.index(flag) + 1] if flag in args else None


def emit(kind, **data):
    if noise := os.getenv("AGP_FIXTURE_STDOUT_NOISE"):
        print(noise)
    print(json.dumps({"event": kind, kind: data}), flush=True)


def delegate(provider):
    request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "new", "arguments": {"provider": provider, "prompt": "child"}},
    }
    response = subprocess.check_output(
        [server["command"], *server["args"]], text=True, input=json.dumps(request) + "\n", timeout=6
    )
    return json.loads(json.loads(response)["result"]["content"][0]["text"])["id"]


def interactive(prompt):
    assert sys.stdout.isatty() and os.tcgetpgrp(0) == os.getpgrp()
    assert not any(flag in args for flag in ("-p", "--input-format", "--output-format"))
    hooks = json.loads((cfg / "hooks.json").read_text())["agent-port"]
    logs = (
        Path.home()
        / ".gemini"
        / "antigravity-cli"
        / "brain"
        / native
        / ".system_generated"
        / "logs"
    )
    logs.mkdir(parents=True, exist_ok=True)
    transcript = logs / "transcript_full.jsonl"

    def notify(event, **fields):
        body = dict(
            hookEventName=event,
            conversationId=native,
            rootConversationId=native,
            transcriptPath=str(transcript),
            **fields,
        )
        command = shlex.split(hooks[event][0]["command"])
        return subprocess.check_output(command, input=json.dumps(body).encode())

    tty.setraw(0)
    number = n
    while True:
        notify("PreInvocation", initialNumSteps=2 * number + 1)
        os.write(1, b"\x1b[32mterminal-ready\x1b[0m")
        if prompt == "ask":
            prompt = os.read(0, 1).decode()
        if prompt == "wait-for-file":
            while not Path("finish").exists():
                time.sleep(0.025)
            response = notify("PostInvocation", initialNumSteps=2 * number + 1)
            if response:
                data = json.loads(response)
                assert data["terminationBehavior"] == "force_continue"
                prompt = data["injectSteps"][-1]["userMessage"]
        if prompt == "sleep":
            time.sleep(60)
        if prompt == "eof":
            return
        number += 1
        state.write_text(str(number))
        if prompt in ("ERROR", "USER_CANCELED", "MAX_INVOCATIONS"):
            notify("Stop", terminationReason=prompt)
            return
        answer = f"{number}:{prompt}"
        if prompt == "echo-key":
            answer = os.environ["GEMINI_API_KEY"]
        if prompt.startswith("delegate "):
            answer = delegate(prompt.split()[1])
        if prompt != "stale":
            row = {
                "step_index": 2 * number - 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "content": answer,
                "thinking": "private-trace",
            }
            with transcript.open("a") as out:
                print(json.dumps(row), file=out)
        notify("Stop", terminationReason="NO_TOOL_CALL", fullyIdle=True)
        data = bytearray()
        while not data.endswith(b"\x1b[201~\r"):
            data.extend(os.read(0, 4096))
        assert data.startswith(b"\x1b[200~")
        prompt = data[6:-7].decode()


assert "--no-server" in args
pty = "--prompt-interactive" in args
streaming = option("--input-format") == "stream-json"
if not pty:
    assert option("--output-format") == "stream-json"
    assert streaming == ("-p" not in args)
settings = json.loads(option("--settings"))
workspace = Path(args[-3] if pty else args[-1])
cfg = workspace / ".agents"
assigned = sorted(p.parent.name for p in cfg.glob("skills/*/SKILL.md"))
if not pty:
    assert ("--disable-slash-commands" in args) == (not assigned)
servers = {}
if "--add-dir" in args and (cfg / "mcp_config.json").exists():
    servers = json.loads((cfg / "mcp_config.json").read_text())["mcpServers"]
if os.getenv("AGP_FIXTURE_NO_AGP_TOOLS") == "1":
    assert "agp" not in servers and "mcp(agp/*)" not in settings["permissions"]["allow"]
else:
    server = servers["agp"]
    assert server["args"][-1] == os.environ["AGP_PARENT"]
    assert "mcp(agp/*)" in settings["permissions"]["allow"]
native = option("--conversation") or "91d62cfd-0c1a-4258-afed-" + (
    os.getenv("AGP_PARENT") or "000000000001"
)
state = Path.home() / native
n = int(state.read_text()) if state.exists() else 0
if path := os.getenv("AGP_AGY_TRACE"):
    with open(path, "a") as out:
        print(
            json.dumps(
                {
                    "argv": args,
                    "assigned": assigned,
                    "instructions": (cfg / "rules/agent-port.md").read_text()
                    if (cfg / "rules/agent-port.md").exists()
                    else "",
                    "servers": list(servers),
                    "settings": settings,
                    "key": os.getenv("GEMINI_API_KEY") == "secret-agy-456",
                    "url": os.getenv("GOOGLE_GEMINI_BASE_URL"),
                    "adc": os.getenv("AGY_ADC_AUTH"),
                    "leaked": "MY_KEY" in os.environ or "GOOGLE_API_KEY" in os.environ,
                }
            ),
            file=out,
        )
if pty:
    interactive(option("--prompt-interactive"))
    sys.exit(0)

if os.getenv("AGP_FIXTURE_AGY_FALLBACK") and option("--mode") == "auto":
    print(
        "warning: --mode auto is not available: AppArmor restricts unprivileged user namespaces "
        "(private-diagnostic); continuing in the default mode.",
        file=sys.stderr,
    )
    print("x" * 9000, file=sys.stderr, flush=True)

emit(
    "init",
    model=option("--model"),
    cwd=os.getcwd(),
    permission_mode="request-review",
    tools=["run_command"],
)
while True:
    if streaming:
        line = sys.stdin.readline()
        if not line:
            break
        request = json.loads(line)
        assert request["event"] == "user"
        prompt = request["message"]["content"]
    else:
        prompt = option("-p")

    def step(kind, index, state, **data):
        emit(
            "step_update",
            conversation_id=native,
            step_index=index,
            state=state,
            step_type=kind,
            **data,
        )

    step("user_input", n * 4, "DONE")
    if prompt == "wait-for-file":
        while not Path("finish").exists():
            time.sleep(0.025)
    if prompt == "sleep":
        time.sleep(60)
    if prompt == "malformed":
        print("not-json", flush=True)
        sys.exit(1)
    if prompt == "soft-deny":
        print(
            'agy: a tool required the "mcp" permission that headless mode cannot prompt for, so it was auto-denied.',
            file=sys.stderr,
            flush=True,
        )
        print("unrelated log line" * 300, file=sys.stderr, flush=True)
    if prompt == "details":
        for state_name in ("ACTIVE", "DONE"):
            step(
                "tool",
                n * 4 + 1,
                state_name,
                tool_info={
                    "name": "run_command",
                    "parameters": {"CommandLine": "run-check"},
                    "output": "Command exited with code 2.\n\nCommand output:\ncheck failed",
                },
            )
        for state_name in ("ACTIVE", "DONE"):
            step(
                "tool",
                n * 4 + 2,
                state_name,
                tool_info={
                    "name": "update_steps",
                    "parameters": {"steps": [{"title": "Run check", "status": "failed"}]},
                },
            )
    if prompt == "tool":
        emit("result", status="WAITING")
        emit("result", status="RUNNING")
        for state_name in ("ACTIVE", "DONE"):
            step(
                "tool",
                n * 4 + 1,
                state_name,
                tool_info={
                    "name": "run_command",
                    "parameters": {"secret": "do-not-journal"},
                    "output": "do-not-journal",
                },
            )
    n += 1
    state.write_text(str(n))
    answer = f"{n}:{prompt}"
    if prompt.startswith("delegate "):
        answer = delegate(prompt.split()[1])
    if prompt == "echo-key":
        answer = os.environ["GEMINI_API_KEY"]
    usage = {
        "input_tokens": 11,
        "output_tokens": 4,
        "thinking_tokens": 2,
        "cache_read_tokens": 3,
        "total_tokens": 17,
    }
    step("agent_response", n * 4 - 1, "ACTIVE", text_delta=answer[:2])
    step(
        "agent_response",
        n * 4 - 1,
        "DONE",
        text_delta=answer[2:],
        usage=None if prompt == "no-step-usage" else usage,
    )
    extra = {}
    if "--json-schema" in args:
        extra["structured_output"] = {"ok": True}
    status = prompt if prompt in ("ERROR", "INVALID", "CANCELED", "INTERRUPTED") else "SUCCESS"
    emit(
        "result",
        conversation_id=native,
        response=answer,
        status=status,
        num_turns=n,
        duration_seconds=n * 0.25,
        usage={k: v * n for k, v in usage.items()},
        **extra,
    )
    if not streaming:
        break
