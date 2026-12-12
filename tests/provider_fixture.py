#!/usr/bin/env python3
"""Offline stand-ins for the two CLI wire protocols. Invoked as real processes."""

import json
import os
import sys
import time


def emit(**event):
    print(json.dumps(event), flush=True)


def read():
    return json.loads(input())


def exercise(prompt):
    if prompt == "sleep":
        time.sleep(60)
    if prompt == "eof":
        sys.exit(1)
    if prompt == "malformed":
        print("not-json", flush=True)
        sys.exit(1)


def claude():
    args = sys.argv
    assert "-p" in args and "stream-json" in args
    server = json.loads(args[args.index("--mcp-config") + 1])["mcpServers"]["agp"]
    assert server["args"][-1] == os.environ["AGP_PARENT"]
    resume = "--resume" in args
    if resume:
        assert args[args.index("--resume") + 1] == "claude-thread"
    prompt = sys.stdin.read()
    emit(type="system", subtype="init", session_id="claude-thread")
    exercise(prompt)
    if prompt == "fail":
        emit(type="result", subtype="error", is_error=True, result="quota exceeded")
        return
    answer = ("resumed:" if resume else "first:") + prompt
    emit(
        type="assistant",
        message={
            "content": [{"type": "tool_use", "name": "Read"}, {"type": "text", "text": answer}]
        },
    )
    emit(type="result", subtype="success", result=answer)


def codex():
    assert "app-server" in sys.argv and "mcp_servers.agp" in str(sys.argv)
    init = read()
    assert init["method"] == "initialize"
    emit(id=init["id"], result={})
    assert read()["method"] == "initialized"
    start = read()
    assert start["params"]["sandbox"] == "workspace-write"
    assert start["params"]["approvalPolicy"] == "never"
    thread = "codex-thread"
    resume = start["method"] == "thread/resume"
    if resume:
        assert start["params"]["threadId"] == thread
    else:
        assert start["method"] == "thread/start"
    emit(id=start["id"], result={"thread": {"id": thread}})
    turn = read()
    assert turn["method"] == "turn/start"
    prompt = turn["params"]["input"][0]["text"]
    if prompt != "early":
        emit(id=turn["id"], result={"turn": {"id": "t"}})
    if prompt == "sleep":
        assert read()["method"] == "turn/interrupt"
        return
    exercise(prompt)
    emit(id=33, method="item/commandExecution/requestApproval", params={})
    assert read()["result"]["decision"] == "decline"
    params = {"threadId": thread, "turnId": "t"}
    answer = ("resumed:" if resume else "first:") + prompt
    for item in [{"type": "commandExecution"}, {"type": "agentMessage", "text": answer}]:
        emit(method="item/completed", params={**params, "item": item})
    result = {"id": "t", "status": "completed"}
    if prompt == "fail":
        result.update(status="failed", error={"message": "quota exceeded"})
    emit(method="turn/completed", params={"threadId": thread, "turn": result})
    if prompt == "early":
        emit(id=turn["id"], result={"turn": {"id": "t"}})
    sys.stdin.read()


if __name__ == "__main__":
    if sys.argv[0].endswith("claude"):
        claude()
    else:
        codex()
