#!/usr/bin/env python3
"""Offline provider doubles. Exercise the real pipes, PTYs, hooks and processes."""

import hashlib
import json
import os
import shlex
import subprocess
import sys
import time
import tty
from datetime import datetime, timezone
from pathlib import Path

args = sys.argv
provider = os.path.basename(args[0])
native = os.environ.get(f"AGP_FIXTURE_{provider.upper()}_ID", provider + "-thread")
resume = "--resume" if provider == "claude" else "resume"


def trace(**event):
    if path := os.environ.get("AGP_FIXTURE_TRACE"):
        with open(path, "a") as out:
            print(json.dumps(event), file=out)


def emit(**event):
    if noise := os.getenv("AGP_FIXTURE_STDOUT_NOISE"):
        print(noise)
    print(json.dumps(event), flush=True)


def read():
    return json.loads(input())


def exercise(prompt):
    if prompt == "wait-for-file":
        while not os.path.exists("finish"):
            time.sleep(0.025)
    if prompt == "sleep":
        time.sleep(60)
    if prompt == "eof":
        sys.exit(1)
    if prompt == "malformed":
        print("not-json", flush=True)
        sys.exit(1)


def answer(prompt, resumed):
    if prompt == "echo-runtime":
        return " ".join(
            os.environ.get(key, "absent")
            for key in ("SANDBOX_ACCESS_TOKEN", "CUSTOM_PRIVATE", "OPENAI_API_KEY", "RUN_LABEL")
        )
    if prompt == "echo-mcp" and provider == "claude":
        config = Path(args[args.index("--mcp-config") + 1])
        servers = json.loads(config.read_text())["mcpServers"]
        return " ".join(
            (servers["db"]["env"]["DATABASE_URI"], servers["remote"]["headers"]["Authorization"])
        )
    if prompt == "echo-credentials":
        return "observed " + " ".join(
            os.getenv(k, "")
            for k in (
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "OPENAI_API_KEY",
                "ANTHROPIC_CUSTOM_HEADERS",
                "AGP_HEADER_0",
            )
        )
    if prompt == "structured":
        return '{"ok": true}'
    if prompt == "wrong-type":
        return '{"ok": 1}'
    return ("resumed:" if resumed else "first:") + prompt


def claude_mode():
    if "--dangerously-skip-permissions" in args:
        assert "--permission-mode" not in args
        return "bypassPermissions"
    if "--permission-mode" in args:
        mode = args[args.index("--permission-mode") + 1]
        return os.environ.get("AGP_FIXTURE_CLAUDE_MODE", mode)


def claude_details(resumed):
    calls = [
        ("Bash", {"command": "run-check", "token": "private-field"}),
        ("Edit", {"file_path": "example.py", "old_string": "a", "new_string": "b"}),
        ("TodoWrite", {"todos": [{"content": "check", "status": "in_progress"}]}),
    ]
    for i, (name, args) in enumerate(calls):
        ident = "c" + str(i)
        parent = "task1" if not i else None
        emit(
            type="assistant",
            parent_tool_use_id=parent,
            message={
                "id": "m" + ident,
                "model": "child" if parent else "fixture",
                "content": [{"type": "tool_use", "name": name, "id": ident, "input": args}],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        )
        emit(
            type="user",
            parent_tool_use_id=parent,
            message={
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": ident,
                        "is_error": not i,
                        "content": "check failed" if not i else "done",
                    },
                ]
            },
            tool_use_result={"exitCode": 2} if not i else {},
        )
    emit(
        type="assistant",
        message={
            "id": "mc2",
            "content": [{"type": "text", "text": "finished"}],
            "usage": {"input_tokens": 10, "output_tokens": 2},
        },
    )
    emit(
        type="result",
        subtype="success",
        result="finished",
        num_turns=3,
        usage={"input_tokens": 30, "cache_read_input_tokens": 8, "output_tokens": 6},
        total_cost_usd=0.15 if resumed else 0.1,
    )


def claude():
    streaming = "--input-format" in args
    assert streaming or "-p" in args
    assert "--output-format" in args and "stream-json" in args
    resumed = resume in args
    while True:
        prompt = read()["message"]["content"] if streaming else sys.stdin.read()
        emit(
            type="system",
            subtype="init",
            session_id=native,
            model="fixture",
            permissionMode=claude_mode(),
        )
        exercise(prompt)
        if prompt == "proxy-error":
            emit(
                type="result",
                subtype="error",
                is_error=True,
                result="HTTP 402 " + os.environ["SANDBOX_ACCESS_TOKEN"],
            )
            sys.exit(1)
        if prompt == "big-output":
            emit(
                type="assistant",
                message={
                    "content": [{"type": "tool_use", "id": "full", "name": "Read", "input": {}}]
                },
            )
            emit(
                type="user",
                message={
                    "content": [
                        {"type": "tool_result", "tool_use_id": "full", "content": "a" * 1_100_000}
                    ]
                },
            )
        if prompt.startswith("steer-"):
            assert streaming and "--replay-user-messages" in args
            for _ in range(2 if prompt == "steer-two" else 1):
                message = read()
                assert message["type"] == "user" and message["message"]["role"] == "user"
                key = message["uuid"]
                emit(type="command_lifecycle", command_uuid=key, state="queued")
                emit(type="user", isReplay=True, uuid="unrelated")
                emit(**{**message, "parent_tool_use_id": "child", "isReplay": True})
                if prompt in ("steer-late", "steer-budget", "steer-broken"):
                    report = (
                        {"usage": {"input_tokens": 10, "output_tokens": 5}, "total_cost_usd": 0.04}
                        if prompt == "steer-budget"
                        else {}
                    )
                    emit(type="result", subtype="success", result="early", **report)
                    if prompt == "steer-broken":
                        print('{"type":', flush=True)
                        return
                    emit(type="command_lifecycle", command_uuid=key, state="started")
                    emit(
                        type="system",
                        subtype="init",
                        session_id=native,
                        permissionMode=claude_mode(),
                    )
                if prompt != "steer-unconfirmed":
                    emit(**message, isReplay=True)
                    prompt = message["message"]["content"]
        if prompt.startswith("/compact"):
            trace(compact=prompt)
            assert "--json-schema" not in args
            if prompt != "/compact skip":
                emit(
                    type="system",
                    subtype="compact_boundary",
                    compact_metadata={"trigger": "manual", "pre_tokens": 400, "post_tokens": 82},
                )
            emit(
                type="result",
                subtype="success",
                result="No summary" if prompt.endswith("skip") else "",
                modelUsage={"fixture": {"contextWindow": 1000}},
            )
            if not streaming:
                return
            continue
        if prompt == "measure":
            emit(
                type="assistant",
                message={
                    "content": [],
                    "usage": {
                        "input_tokens": 100,
                        "cache_read_input_tokens": 200,
                        "cache_creation_input_tokens": 90,
                        "output_tokens": 10,
                    },
                },
            )
            emit(
                type="assistant",
                parent_tool_use_id="subagent",
                message={"content": [], "usage": {"input_tokens": 5000}},
            )
            emit(
                type="result",
                subtype="success",
                result="measured",
                usage={"input_tokens": 5600},
                modelUsage={
                    "fixture": {"contextWindow": 1000, "inputTokens": 99999},
                    "other": {"contextWindow": 6000},
                },
            )
            if not streaming:
                return
            continue
        if prompt in ("report-blocked", "report-done"):
            request = {
                "id": 1,
                "jsonrpc": "2.0",
                "method": "tools/call",
                "params": {
                    "name": "report",
                    "arguments": {
                        "state": prompt.split("-")[1],
                        "summary": "fixture progress",
                    },
                },
            }
            response = subprocess.check_output(
                [server["command"], *server["args"]],
                input=json.dumps(request) + "\n",
                text=True,
                timeout=5,
            )
            assert not json.loads(response)["result"].get("isError")
        if prompt == "denied":
            emit(
                type="result",
                subtype="success",
                result="partial",
                permission_denials=[{"tool_name": "Write"}],
            )
            return
        if prompt == "echo-error":
            emit(
                type="result",
                subtype="error",
                is_error=True,
                result=answer("echo-credentials", False),
            )
            return
        if prompt == "echo-stderr":
            print(answer("echo-credentials", False), file=sys.stderr, flush=True)
            sys.exit(1)
        if prompt == "fail":
            emit(type="result", subtype="error", is_error=True, result="quota exceeded")
            return
        if prompt == "native-budget":
            emit(
                type="assistant",
                message={"content": [], "usage": {"input_tokens": 42, "output_tokens": 1}},
            )
            emit(
                type="result",
                subtype="error_max_budget_usd",
                is_error=True,
                usage={"input_tokens": 0, "output_tokens": 0},
                total_cost_usd=0.1,
                modelUsage={
                    "fixture": {"inputTokens": 42, "outputTokens": 9, "cacheReadInputTokens": 6}
                },
            )
            return
        if prompt == "details":
            claude_details(resumed)
            if not streaming:
                return
            resumed = True
            continue
        text = answer(prompt, resumed)
        emit(
            type="assistant",
            message={
                "content": [{"type": "tool_use", "name": "Read"}, {"type": "text", "text": text}]
            },
        )
        if prompt == "structured" and "--json-schema" in args:
            emit(
                type="result",
                subtype="success",
                result="",
                structured_output={"ok": True},
                total_cost_usd=0.1,
            )
        else:
            emit(type="result", subtype="success", result=text)
        if not streaming or prompt == "exit-after":
            return
        resumed = True


def command_result(prompt, protocol=False):
    item = {"type": "commandExecution" if protocol else "command_execution"}
    if protocol and prompt == "masked-denial":
        item.update(status="failed", exitCode=1, aggregatedOutput="Command denied by sandbox")
        path = next(Path(os.environ["CODEX_HOME"]).rglob(f"rollout-*{native}.jsonl"))
        with path.open("a") as out:
            for kind, fields in [
                ("function_call", {"name": "exec_command"}),
                (
                    "function_call_output",
                    {"output": "Process exited with code 1\nOutput:\nSandbox(SeccompInstall)\n"},
                ),
            ]:
                row = {
                    "type": "response_item",
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "payload": {"type": kind, "call_id": "test", **fields},
                }
                print(json.dumps(row), file=out)
    if prompt in ("sandbox-failure", "ordinary-failure"):
        output = "Permission denied"
        if prompt == "sandbox-failure":
            output = "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted\nprivate-detail"
        item["exitCode" if protocol else "exit_code"] = 1
        item["aggregatedOutput" if protocol else "aggregated_output"] = output
        item["status"] = "failed"
    return item


def codex_details(prompt, resumed, params=None):
    command = {
        "id": "c0",
        "command": "run-check",
        "type": "commandExecution" if params else "command_execution",
    }
    edit = {
        "id": "c1",
        "type": "fileChange" if params else "file_change",
        "changes": [
            {
                "path": "example.py",
                "kind": {"type": "update"} if params else "update",
                "diff": "-a\n+b",
            }
        ],
    }
    mcp = {
        "id": "c2",
        "type": "mcpToolCall" if params else "mcp_tool_call",
        "server": "demo",
        "tool": "lookup",
        "arguments": {"key": "x"},
        "result": {"content": [{"type": "text", "text": "found"}]},
    }
    n = 2 if resumed else 1
    if not params:
        emit(type="item.started", item=command)
        output = "🐍\n" * 80000 if prompt == "big" else "check failed"
        emit(type="item.completed", item={**command, "aggregated_output": output, "exit_code": 2})
        for item in (
            edit,
            mcp,
            {"type": "todo_list", "items": [{"text": "check", "completed": True}]},
        ):
            emit(type="item.completed", item=item)
        emit(type="item.completed", item={"type": "agent_message", "text": "finished"})
        emit(
            type="turn.completed",
            usage={"input_tokens": n * 30, "cached_input_tokens": n * 8, "output_tokens": n * 6},
        )
        return
    emit(method="item/started", params={**params, "item": command})
    for extra, text in [
        ({"threadId": "unrelated"}, "foreign"),
        ({"turnId": "old"}, "stale"),
        ({}, "check"),
    ]:
        emit(
            method="item/commandExecution/outputDelta",
            params={**params, **extra, "itemId": "c0", "delta": text},
        )
    if prompt == "live":
        while not Path("finish").exists():
            time.sleep(0.02)
    emit(
        method="turn/plan/updated",
        params={**params, "plan": [{"step": "check", "status": "completed"}]},
    )
    for item in ({**command, "aggregatedOutput": "check failed", "exitCode": 2}, edit, mcp):
        emit(method="item/completed", params={**params, "item": item})
    last = {"inputTokens": 30, "cachedInputTokens": 8, "outputTokens": 6, "totalTokens": 36}
    for _ in range(2):
        emit(
            method="thread/tokenUsage/updated",
            params={
                **params,
                "tokenUsage": {
                    "last": last,
                    "total": {key: value * n for key, value in last.items()},
                },
            },
        )


def codex_exec():
    assert "--json" in args and args[-1] == "-"
    prompt = sys.stdin.read()
    emit(type="thread.started", thread_id=native)
    exercise(prompt)
    if prompt == "fail":
        emit(type="turn.failed", error={"message": "quota exceeded"})
        return
    if prompt == "sandbox-startup":
        print("error running landlock: Sandbox(LandlockRestrict)\nprivate-detail", file=sys.stderr)
        sys.exit(1)
    if prompt in ("details", "big"):
        return codex_details(prompt, resume in args)
    emit(type="item.completed", item=command_result(prompt))
    emit(
        type="item.completed",
        item={"type": "agent_message", "text": answer(prompt, resume in args)},
    )
    emit(type="turn.completed")


def skill_roots(request):
    assert request["method"] == "skills/extraRoots/set"
    roots = request["params"]["extraRoots"]
    assert all((Path(root) / "SKILL.md").is_file() for root in roots)
    trace(roots=roots)
    if os.getenv("AGP_FIXTURE_NO_SKILLS"):
        return {"id": request["id"], "error": {"code": -32601, "message": "unknown method"}}
    return {"id": request["id"], "result": {}}


def codex_socket():
    from websockets.sync.server import unix_serve

    sock = Path(args[args.index("--listen") + 1].removeprefix("unix://"))
    assert sock.parent.stat().st_mode & 0o077 == 0
    trace(socket=str(sock), server_pid=os.getpid())
    (sock.parent / "fixture.json").write_text(json.dumps(args))

    def handle(conn):
        init = json.loads(conn.recv())
        assert init["method"] == "initialize"
        conn.send(json.dumps({"id": init["id"], "result": {}}))
        assert json.loads(conn.recv())["method"] == "initialized"
        for raw in conn:
            msg = json.loads(raw)
            method, params = msg["method"], msg["params"]
            if method == "skills/extraRoots/set":
                conn.send(json.dumps(skill_roots(msg)))
                continue
            if method == "thread/loaded/list":
                result = {"data": ["child", native]}
            elif method == "thread/read":
                sid = params["threadId"]
                result = {
                    "thread": {
                        "id": sid,
                        "source": "vscode",
                        "status": {"type": "active"},
                        "parentThreadId": native if sid == "child" else None,
                    }
                }
            elif method == "thread/turns/list":
                assert params["threadId"] == native
                result = {"data": [{"status": "inProgress", "id": "pinned"}]}
            else:
                assert method == "turn/steer"
                assert params["threadId"] == native and params["expectedTurnId"] == "pinned"
                text = params["input"][0]["text"]
                if text == "reject":
                    conn.send(json.dumps({"id": msg["id"], "error": {"message": "changed"}}))
                    continue
                (sock.parent / "correction").write_text(text)
                result = {"turnId": "pinned"}
            conn.send(json.dumps({"id": msg["id"], "result": result}))

    with unix_serve(handle, str(sock)) as server:
        server.serve_forever()


def codex():
    assert "app-server" in args
    init = read()
    assert init["method"] == "initialize"
    emit(id=init["id"], result={})
    assert read()["method"] == "initialized"
    start = read()
    if start["method"] == "skills/extraRoots/set":
        reply = skill_roots(start)
        emit(**reply)
        if "error" in reply:
            return
        start = read()
    if start["method"] == "config/read":
        config = {"developer_instructions": "Existing instructions"}
        if existing := os.environ.get("AGP_FIXTURE_WRITABLE_ROOT"):
            config["sandbox_workspace_write"] = {"writable_roots": [existing]}
        emit(id=start["id"], result={"config": config})
        if "mcp_servers.agp" not in str(args) and os.getenv("AGP_FIXTURE_NO_AGP_TOOLS") != "1":
            return
        start = read()
    if start["method"] == "thread/list":
        trace(list_threads=start["params"])
        row = {"id": native, "cwd": os.getcwd(), "source": "exec", "ephemeral": False}
        reply = {"result": {"data": [row], "nextCursor": None}}
        if override := os.environ.get("AGP_FIXTURE_CODEX_LIST"):
            reply = json.loads(override)
        emit(id=start["id"], **reply)
        if not (line := sys.stdin.readline()):
            return
        start = json.loads(line)
    trace(start=start)
    policy = start["params"].get("approvalPolicy")
    reviewer = start["params"].get("approvalsReviewer")
    assert (policy, reviewer, start["params"].get("sandbox")) in (
        (None, None, None),
        ("on-request", "auto_review", "workspace-write"),
        ("never", None, "workspace-write"),
        ("never", None, "danger-full-access"),
    )
    resumed = start["method"] == "thread/resume"
    if resumed:
        assert start["params"]["threadId"] == native
    else:
        assert start["method"] == "thread/start"
    config = start["params"].get("config", {})
    roots = config.get("sandbox_workspace_write", {}).get("writable_roots", [])
    emit(
        id=start["id"],
        result={
            "thread": {"id": os.getenv("AGP_FIXTURE_RETURNED_ID", native)},
            "model": "fixture",
            "approvalPolicy": policy,
            "approvalsReviewer": os.environ.get("AGP_FIXTURE_REVIEWER", reviewer),
            "sandbox": {
                "type": os.environ.get(
                    "AGP_FIXTURE_SANDBOX",
                    "dangerFullAccess"
                    if start["params"].get("sandbox") == "danger-full-access"
                    else "workspaceWrite",
                ),
                "writableRoots": roots,
            },
            "reasoningEffort": config.get("model_reasoning_effort"),
        },
    )
    for line in sys.stdin:
        turn = json.loads(line)
        if turn["method"] == "thread/compact/start":
            trace(compact=turn["params"])
            assert turn["params"] == {"threadId": native}
            tid = "compact-" + str(turn["id"])
            params = {"threadId": native, "turnId": tid}
            emit(method="turn/started", params={"threadId": native, "turn": {"id": tid}})
            emit(id=turn["id"], result={})
            behavior = os.environ.get("AGP_FIXTURE_COMPACT")
            if behavior == "sleep":
                assert read()["method"] == "turn/interrupt"
                return
            if behavior != "missing":
                codex_usage(tid, 85)
                emit(
                    method="item/completed",
                    params={**params, "item": {"type": "contextCompaction"}},
                )
            result = {"id": tid, "status": "completed"}
            if behavior == "fail":
                result.update(status="failed", error={"message": "cannot summarize"})
            emit(method="turn/completed", params={"threadId": native, "turn": result})
            continue
        assert turn["method"] == "turn/start"
        trace(turn=turn["params"])
        prompt = turn["params"]["input"][0]["text"]
        turn_id = str(turn["id"])
        ack = {"turn": {"id": turn_id}}
        if prompt == "measure":
            codex_usage(turn_id, 400)
            codex_usage("different", 900)
        if prompt != "early":
            emit(id=turn["id"], result=ack)
        if prompt == "budget-stream":
            codex_usage("different", 500)
            for value in (10, 10, 25):
                emit(
                    method="thread/tokenUsage/updated",
                    params={
                        "threadId": native,
                        "turnId": turn_id,
                        "tokenUsage": {
                            "last": {"totalTokens": 10 if value == 10 else 15},
                            "total": {"totalTokens": value},
                        },
                    },
                )
            assert read()["method"] == "turn/interrupt"
            return
        if prompt.startswith("steer-"):
            for _ in range(2 if prompt == "steer-two" else 1):
                message = read()
                assert message["method"] == "turn/steer"
                params = message["params"]
                assert params["threadId"] == native and params["expectedTurnId"] == turn_id
                assert params["input"][0]["type"] == "text"
                trace(correction=params["input"][0]["text"])
                emit(id="unrelated", result={"turnId": turn_id})
                if prompt == "steer-block":
                    assert read()["method"] == "turn/interrupt"
                    return
                if prompt == "steer-reject":
                    emit(id=message["id"], error={"code": -32602, "message": "turn changed"})
                elif prompt == "steer-wrong":
                    emit(id=message["id"], result={"turnId": "other"})
                elif prompt != "steer-unconfirmed":
                    emit(id=message["id"], result={"turnId": turn_id})
                    prompt = params["input"][0]["text"]
        if prompt == "sleep":
            assert read()["method"] == "turn/interrupt"
            return
        exercise(prompt)
        if policy != "never":
            emit(id=33, method="item/commandExecution/requestApproval", params={})
            assert read()["result"]["decision"] == "decline"
        params = {"threadId": native, "turnId": turn_id}
        if prompt in ("details", "live", "early"):
            codex_details(prompt, resumed, params)
        else:
            emit(
                method="item/completed",
                params={**params, "item": command_result(prompt, protocol=True)},
            )
        emit(
            method="item/completed",
            params={**params, "item": {"type": "agentMessage", "text": answer(prompt, resumed)}},
        )
        result = {"id": turn_id, "status": "completed"}
        if prompt == "fail":
            result.update(status="failed", error={"message": "quota exceeded"})
        emit(method="turn/completed", params={"threadId": native, "turn": result})
        if prompt == "early":
            emit(id=turn["id"], result=ack)
        if prompt == "exit-after":
            return
        resumed = True


def codex_usage(turn, used):
    emit(
        method="thread/tokenUsage/updated",
        params={
            "threadId": native,
            "turnId": turn,
            "tokenUsage": {
                "last": {"totalTokens": used},
                "total": {"totalTokens": 60000},
                "modelContextWindow": 1000,
            },
        },
    )


def terminal():
    assert sys.stdout.isatty() and os.tcgetpgrp(0) == os.getpgrp()
    assert "-p" not in args and "exec" not in args and "app-server" not in args
    if provider == "codex":
        assert "--remote" in args
        command = json.loads(next(arg[7:] for arg in server_args if arg.startswith("notify=")))
    else:
        assert args.count("--settings") == 1
        settings = json.loads(args[args.index("--settings") + 1])
        if "--dangerously-skip-permissions" in args:
            assert settings["skipDangerousModePermissionPrompt"] is True
        else:
            assert "skipDangerousModePermissionPrompt" not in settings
        hooks = settings["hooks"]
    prompt = args[args.index("--") + 1]
    resumed = resume in args
    tty.setraw(0)
    while True:
        os.write(1, b"\x1b[32mterminal-ready\x1b[0m")
        if prompt == "ask":
            prompt = os.read(0, 1).decode()
        if prompt == "eof":
            return
        exercise(prompt)
        if provider == "codex" and (correction := sock.parent / "correction").exists():
            prompt = correction.read_text()
            correction.unlink()
        text = answer(prompt, resumed)
        if provider == "codex":
            payload = {
                "type": "agent-turn-complete",
                "thread-id": native,
                "last-assistant-message": text,
            }
            subprocess.run([*command, json.dumps(payload)], check=True)
        else:
            event = "StopFailure" if prompt == "fail" else "Stop"
            command = shlex.split(hooks[event][0]["hooks"][0]["command"])
            payload = {
                "hook_event_name": event,
                "permission_mode": claude_mode(),
                "session_id": native,
                "last_assistant_message": text,
                "error": "quota exceeded",
            }
            response = subprocess.check_output(command, input=json.dumps(payload).encode())
            if response:
                data = json.loads(response)["hookSpecificOutput"]
                assert data["hookEventName"] == event == "Stop"
                prompt = data["additionalContext"].split("\n", 1)[1]
                continue
        if prompt == "exit-after":
            return
        data = bytearray()
        while not data.endswith(b"\x1b[201~\r"):
            data.extend(os.read(0, 4096))
        assert data.startswith(b"\x1b[200~")
        prompt = data[6:-7].decode()
        resumed = True


if __name__ == "__main__":
    schema = None
    if "--output-schema" in args:
        schema = json.loads(Path(args[args.index("--output-schema") + 1]).read_text())
    trace(argv=args[1:], schema=schema)
    assert "AGP_ALLOW_BYPASS" not in os.environ
    if os.getenv("AGP_FIXTURE_ENDPOINTS"):
        keys = (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
            "OPENAI_API_KEY",
            "MY_KEY",
            "ALT_KEY",
            "MY_HEADER",
            "ANTHROPIC_CUSTOM_HEADERS",
            "AGP_HEADER_0",
        )
        trace(
            endpoint={
                "values": {
                    k: hashlib.sha256(os.environ[k].encode()).hexdigest()
                    for k in keys
                    if k in os.environ
                },
                "claude": os.getenv("ANTHROPIC_BASE_URL"),
                "codex": os.getenv("OPENAI_BASE_URL"),
                "model": os.getenv("ANTHROPIC_MODEL"),
                "pid": os.getpid(),
            }
        )
    if os.getenv("AGP_FIXTURE_NO_AGP_TOOLS") == "1":
        assert "agport.mcp" not in str(args) and "mcp_servers.agp" not in str(args)
        assert "mcp__agp__" not in str(args) and "AGP delegation" not in str(args)
        if "--mcp-config" in args:
            path = Path(args[args.index("--mcp-config") + 1])
            assert "agp" not in json.loads(path.read_text())["mcpServers"]
    elif provider == "claude":
        config = args[args.index("--mcp-config") + 1]
        if not config.startswith("{"):
            config = Path(config).read_text()
        server = json.loads(config)["mcpServers"]["agp"]
        assert server["args"][-1] == os.environ["AGP_PARENT"]
        if "--plugin-dir" in args:
            root = Path(args[args.index("--plugin-dir") + 1])
            assert json.loads((root / ".claude-plugin/plugin.json").read_text())["name"] == "agp"
            trace(assigned=sorted(p.parent.name for p in root.glob("skills/*/SKILL.md")))
    elif "app-server" not in args or "mcp_servers.agp" in str(args):
        server_args = args
        if "--remote" in args:
            sock = Path(args[args.index("--remote") + 1].removeprefix("unix://"))
            assert sock.is_socket()
            server_args = json.loads((sock.parent / "fixture.json").read_text())
            if 'approvals_reviewer="auto_review"' in server_args:
                assert 'approval_policy="on-request"' in server_args
                assert 'sandbox_mode="workspace-write"' in server_args
            elif 'approval_policy="never"' in server_args:
                assert any(
                    a in server_args
                    for a in ('sandbox_mode="workspace-write"', 'sandbox_mode="danger-full-access"')
                )
            else:
                assert not any(
                    a.startswith(("approval_policy=", "approvals_reviewer=", "sandbox_mode="))
                    for a in server_args
                )
        assert "mcp_servers.agp" in str(server_args) and "agport.mcp" in str(server_args)
    if resume in args:
        target = args[args.index(resume) + 1]
        assert target == native or (provider == "codex" and "exec" in args and target == "--last")
    if sys.stdin.isatty():
        terminal()
    elif provider == "claude":
        claude()
    elif "exec" in args:
        codex_exec()
    elif "--listen" in args:
        codex_socket()
    else:
        codex()
