"""Command line for people and shell-based agents."""

import argparse
import json
import sys
import time

from .client import Client, Session
from .common import PROVIDERS, PortError


def parser():
    top = argparse.ArgumentParser(prog="agp", description="Persistent local agent sessions")
    sub = top.add_subparsers(dest="command", required=True)

    def command(name, help, session=False):
        p = sub.add_parser(name, help=help, description=help)
        if session:
            p.add_argument("session", help="session ID or name")
        p.add_argument("--json", action="store_true", help="print machine-readable output")
        return p

    new = command("new", "create a session and optionally start a turn")
    new.add_argument("provider", choices=PROVIDERS)
    new.add_argument("-n", "--name")
    new.add_argument("-C", "--cwd")
    new.add_argument("-m", "--model")
    new.add_argument("--worktree", action="store_true", help="create a Git worktree from HEAD")
    new.add_argument("-p", "--prompt", help="initial prompt, or - for stdin")
    send = command("send", "start a turn", True)
    send.add_argument("prompt", help="message, or - for stdin")
    wait = command("wait", "wait for a turn and print its answer", True)
    wait.add_argument("--turn", type=int, help="defaults to the current or most recent turn")
    for p in (new, send, wait):
        if p != wait:
            p.add_argument("-w", "--wait", action="store_true", help="print the final answer")
        p.add_argument(
            "-t", "--timeout", type=float, help="wait deadline in seconds, leaves turn running"
        )
    command("ls", "list sessions").add_argument(
        "-a", "--all", action="store_true", help="include closed sessions"
    )
    command("show", "inspect session metadata", True)
    logs = command("logs", "read a page of events", True)
    logs.add_argument("--limit", type=int, default=100)
    logs.add_argument("--after", type=int, help="start after this sequence, defaults to tail")
    attach = command("attach", "watch this session live, Ctrl-C to detach", True)
    attach.add_argument("--after", type=int, default=0)
    command("interrupt", "stop the current turn", True).add_argument(
        "--tree", action="store_true", help="also interrupt descendants"
    )
    command("diff", "show Git status and tracked changes against HEAD", True)
    command("close", "archive an idle session, retaining its files and journal", True)
    command("start", "start the daemon if needed")
    command("status", "inspect the daemon without starting it")
    command("stop", "stop the daemon and interrupt running turns")
    sub.add_parser("mcp", help="serve tools over standard input/output")
    web = sub.add_parser("dashboard", help="run a read-only local dashboard")
    web.add_argument("--port", type=int, default=8765)
    web.add_argument(
        "--snapshot", metavar="PATH", help="write private standalone HTML instead of serving"
    )
    return top


def output(result, as_json):
    if as_json:
        print(json.dumps(result, ensure_ascii=False), flush=True)
    elif isinstance(result, list):
        print(
            f"{'ID':12}  {'NAME':16}  {'PROVIDER':8}  {'STATE':11}  {'TURN':4}  {'PARENT':12}  DIRECTORY"
        )
        for r in result:
            print(
                f"{r['id']}  {r['name'] or '-':16}  {r['provider']:8}  {r['status']:11}  "
                f"{r['turn']:4}  {r['parent'] or '-':12}  {r['cwd']}"
            )
    elif isinstance(result, dict):
        for key, value in result.items():
            if value is not None:
                print(f"{key:12} {value}")
    else:
        print(result)


def execute(a):
    op = a.command
    if op == "mcp":
        from .mcp import serve

        return serve(Client())
    if op == "dashboard":
        from .dashboard import serve

        return serve(a.port, a.snapshot)
    client = Client(autostart=op not in ("status", "stop"))
    args = {"session": a.session} if hasattr(a, "session") else {}
    if op in ("new", "send", "wait"):
        if op != "wait":
            prompt = sys.stdin.read() if a.prompt == "-" else a.prompt
            if op == "new":
                if a.wait and not prompt:
                    raise PortError("--wait needs --prompt")
                row = client.create(
                    a.provider,
                    name=a.name,
                    cwd=a.cwd,
                    model=a.model,
                    prompt=prompt,
                    worktree=a.worktree,
                )
            else:
                row = client.call("send", **args, prompt=prompt)
            if not a.wait:
                output(row if a.json else row["id"], a.json)
                return 0
            args = {"session": row["id"], "turn": row["turn"]}
        else:
            args["turn"] = a.turn
        result = client.wait(**args, timeout=a.timeout)
        if a.json:
            output(result, True)
        elif result["status"] != "completed":
            print(result["error"], file=sys.stderr)
        else:
            print(result["answer"])
        return int(result["status"] != "completed")
    if op in ("logs", "attach"):
        if op == "logs":
            events = client.call(
                "events", **args, after=a.after or 0, tail=a.after is None, limit=a.limit
            )
            if a.json:
                output(events, True)
                return
        else:
            events = Session(a.session, client=client).events(after=a.after, follow=True)
        for event in events:
            stamp = time.strftime("%H:%M:%S", time.localtime(event["at"]))
            line = f"{stamp}  {event['seq']:>5}  {event['kind']:>12}  {event['text']}"
            output(event if a.json else line, a.json)
            sys.stdout.flush()
        return
    if op == "ls":
        args["all"] = a.all
        op = "list"
    if op == "interrupt":
        args["tree"] = a.tree
    output(client.call("status" if op == "start" else op, **args), a.json)


def main():
    args = parser().parse_args()
    try:
        sys.exit(execute(args))
    except (PortError, TimeoutError, ValueError, OSError) as exc:
        if getattr(args, "json", False):
            output({"error": str(exc)}, True)
        else:
            print(f"agp: {exc}", file=sys.stderr)
        sys.exit(124 if isinstance(exc, TimeoutError) else 1)
    except KeyboardInterrupt:
        sys.exit(130)
