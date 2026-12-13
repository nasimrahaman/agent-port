"""Explicit, operator-only control of threads on the existing local Codex daemon."""

import asyncio
import json

from . import __version__
from .common import MAX_FRAME, PortError
from .native import provider_home


async def command(socket, sid, prompt):
    serial = 0

    async def request(method, **params):
        nonlocal serial
        serial += 1
        await socket.send(json.dumps({"id": serial, "method": method, "params": params}))
        while True:
            msg = json.loads(await socket.recv())
            if "method" in msg or msg.get("id") != serial:
                continue
            if msg.get("error"):
                raise PortError(msg["error"]["message"])
            return msg["result"]

    await request("initialize", clientInfo={"name": "agport", "version": __version__})
    await socket.send(json.dumps({"method": "initialized"}))
    # thread/read is metadata-only. Never resume here or override the owner's
    # sandbox, model or approval policy.
    thread = (await request("thread/read", threadId=sid))["thread"]
    state = thread["status"]["type"]
    if thread["id"] != sid or state not in ("active", "idle"):
        raise PortError("Thread is not loaded on the local Codex daemon")
    inputs = [{"type": "text", "text": prompt, "text_elements": []}]
    if state == "idle":
        if prompt is None:
            raise PortError("No active turn to interrupt")
        reply = await request("turn/start", threadId=sid, input=inputs)
        return {"action": "started", "turn_id": reply["turn"]["id"]}

    latest = await request(
        "thread/turns/list", threadId=sid, limit=1, sortDirection="desc", itemsView="notLoaded"
    )
    turns = latest["data"]
    if not turns or turns[0]["status"] != "inProgress":
        raise PortError("No active turn found. Refresh the session state.")
    turn = turns[0]["id"]
    if prompt is None:
        await request("turn/interrupt", threadId=sid, turnId=turn)
        return {"action": "interrupted", "turn_id": turn}
    await request("turn/steer", threadId=sid, expectedTurnId=turn, input=inputs)
    return {"action": "steered", "turn_id": turn}


async def control(item, prompt=None):
    if item.provider == "claude" and prompt is None:
        raise PortError("Use the original Claude terminal to interrupt a live session.")
    if item.provider != "codex" or item.status != "open":
        raise PortError(
            "Live control requires a loaded Codex thread. For a saved session, use agp adopt."
        )
    try:
        from websockets.asyncio.client import unix_connect
        from websockets.exceptions import WebSocketException
    except ImportError as e:
        raise PortError("Install agport[live] and restart agp for live Codex control") from e
    path = provider_home("codex") / "app-server-control" / "app-server-control.sock"
    try:
        async with unix_connect(
            str(path), open_timeout=3, close_timeout=1, max_size=MAX_FRAME
        ) as sock:
            reply = await asyncio.wait_for(command(sock, item.native_id, prompt), 12)
    except (OSError, WebSocketException, asyncio.TimeoutError, KeyError, ValueError) as e:
        raise PortError(
            f"Codex daemon request failed ({type(e).__name__}). Inspect before retrying."
        ) from e
    return {"id": item.ref, **reply}
