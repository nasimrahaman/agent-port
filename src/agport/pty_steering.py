"""Correct an interactive turn without sending keystrokes to a possible dialog."""

import asyncio
import json
import os
import tempfile

from .common import MAX_FRAME, PortError
from .steering import codex_input


async def submit(channel, key, seq, prompt):
    terminal = channel.terminal
    if terminal.codex_socket:
        await asyncio.wait_for(steer_codex(channel, key, prompt), 12)
        return
    # Hook processes run independently. Publish complete files in journal order
    # in the worker's private directory, never in the project or on the command line.
    directory = terminal.result.parent
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
        out.write(prompt.encode())
    os.replace(out.name, directory / f"steer-{seq:020}")


def respond(result, payload):
    """Run inside a provider hook. Only the main agent can claim a correction."""
    claude = payload.get("hook_event_name")
    agy = payload.get("hookEventName")
    if claude in ("PostToolUse", "Stop"):
        if payload.get("agent_id"):
            return True
    elif agy == "PostInvocation":
        sid = payload.get("conversationId")
        if not sid or payload.get("rootConversationId", sid) != sid:
            return True
    else:
        return False
    claimed = []
    for path in sorted(result.parent.glob("steer-*[0-9]")):
        # Parallel tool callbacks must never deliver the same correction twice.
        target = path.with_suffix(".claimed")
        try:
            path.rename(target)
        except FileNotFoundError:
            continue
        claimed.append(target)
    if not claimed:
        return False
    prompts = [p.read_text(encoding="utf-8") for p in claimed]
    if claude:
        # A Stop with additional context continues the current Claude turn.
        context = "\n\n".join("User follow-up from agent-port:\n" + p for p in prompts)
        reply = {"hookSpecificOutput": {"hookEventName": claude, "additionalContext": context}}
    else:
        reply = {
            "injectSteps": [{"userMessage": p} for p in prompts],
            "terminationBehavior": "force_continue",
        }
    print(json.dumps(reply, ensure_ascii=False), flush=True)
    for path in claimed:
        path.with_suffix(".sent").touch()
        path.unlink()
    return True


def collect(channel):
    for key, (seq, _) in list(channel.pending.items()):
        receipt = channel.terminal.result.parent / f"steer-{seq:020}.sent"
        if receipt.exists():
            receipt.unlink()
            channel.resolve(key, "delivered")


async def active_turn(client, terminal):
    """Only inspect the TUI's own private server. Never start, resume or pick a child."""
    if terminal.native_id:
        ids = [terminal.native_id]
    else:
        loaded = await client.request("thread/loaded/list", {"limit": 100})
        if loaded.get("nextCursor"):
            raise PortError("Cannot identify a unique Codex terminal thread")
        ids = loaded["data"]
    roots = []
    for sid in ids:
        thread = (await client.request("thread/read", {"threadId": sid}))["thread"]
        if (
            thread["id"] == sid
            and not thread.get("parentThreadId")
            and thread.get("source") in ("cli", "vscode")
            and thread["status"]["type"] == "active"
        ):
            roots.append(sid)
    if not roots:
        return None
    if len(roots) != 1:
        raise PortError("Cannot identify a unique Codex terminal thread")
    sid = roots[0]
    page = await client.request(
        "thread/turns/list",
        {"threadId": sid, "limit": 1, "sortDirection": "desc", "itemsView": "notLoaded"},
    )
    if page["data"] and page["data"][0]["status"] == "inProgress":
        return sid, page["data"][0]["id"]
    return None


async def steer_codex(channel, key, prompt):
    from websockets.asyncio.client import unix_connect
    from websockets.exceptions import WebSocketException

    from .providers import Codex

    terminal = channel.terminal
    try:
        async with unix_connect(
            str(terminal.codex_socket), open_timeout=3, close_timeout=1, max_size=MAX_FRAME
        ) as socket:
            client = Codex(None, socket)
            client.emit = lambda *_: None
            await client.initialize()
            while not channel.closed and not terminal.result.exists():
                target = await active_turn(client, terminal)
                if target:
                    break
                await asyncio.sleep(0.1)
            else:
                return
            if channel.closed or terminal.result.exists():
                return
            sid, turn = target
            if channel.turn_id is not None and (channel.thread, channel.turn_id) != target:
                raise PortError("Codex terminal turn changed")
            channel.thread, channel.turn_id = target
            reply = await client.request(
                "turn/steer",
                {"threadId": sid, "expectedTurnId": turn, "input": codex_input(prompt)},
            )
            channel.codex_response({"id": key, "result": reply})
    except PortError:
        raise PortError("Codex rejected the correction. Check the active terminal turn.") from None
    except (WebSocketException, ValueError, KeyError, TypeError, IndexError) as exc:
        raise OSError("Unconfirmed Codex terminal correction") from exc
