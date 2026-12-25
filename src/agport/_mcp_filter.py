"""Private stdio relay for one filtered MCP server. Run in an isolated interpreter."""

import json
import logging
import sys
from contextlib import AsyncExitStack

import anyio
import httpx
from mcp import types
from mcp.client.stdio import StdioServerParameters, stdio_client
from mcp.client.streamable_http import streamable_http_client
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage


def denied(request_id):
    return SessionMessage(
        types.JSONRPCMessage(
            types.JSONRPCError(
                jsonrpc="2.0",
                id=request_id,
                error=types.ErrorData(code=-32602, message="MCP tool denied by AGP"),
            )
        )
    )


async def relay(config, downstream, upstream):
    """Preserve both directions of JSON-RPC, including server requests and pagination."""
    allowed = set(config["allowed_tools"]) if "allowed_tools" in config else None
    blocked = set(config.get("denied_tools", ()))
    listings = set()

    def visible(name):
        return (
            isinstance(name, str) and name not in blocked and (allowed is None or name in allowed)
        )

    async def forward(incoming, outgoing, from_client):
        async for message in incoming:
            if isinstance(message, Exception):
                raise message
            body = message.message.root
            if from_client:
                # A stale catalog or a guessed tool name must not authorize a call.
                if getattr(body, "method", None) == "tools/call":
                    if not isinstance(body, types.JSONRPCRequest):
                        continue
                    if not visible((body.params or {}).get("name")):
                        await downstream[1].send(denied(body.id))
                        continue
                if isinstance(body, types.JSONRPCRequest) and body.method == "tools/list":
                    listings.add(body.id)
            elif (
                isinstance(body, (types.JSONRPCResponse, types.JSONRPCError))
                and body.id in listings
            ):
                listings.remove(body.id)
                if isinstance(body, types.JSONRPCResponse):
                    body.result["tools"] = [
                        item for item in body.result["tools"] if visible(item.get("name"))
                    ]
            await outgoing.send(message)
        tasks.cancel_scope.cancel()

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(forward, downstream[0], upstream[1], True)
        tasks.start_soon(forward, upstream[0], downstream[1], False)


async def main(config):
    async with AsyncExitStack() as stack:
        if "url" in config:
            client = await stack.enter_async_context(
                httpx.AsyncClient(
                    headers=config.get("headers"), timeout=httpx.Timeout(30, read=300)
                )
            )
            transport = streamable_http_client(config["url"], http_client=client)
        else:
            transport = stdio_client(
                StdioServerParameters(
                    command=config["command"], args=config.get("args", []), env=config.get("env")
                )
            )
        upstream = await stack.enter_async_context(transport)
        downstream = await stack.enter_async_context(stdio_server())
        async with downstream[1]:
            await relay(config, downstream, upstream)


if __name__ == "__main__":
    # Transport diagnostics may include the URL, headers or upstream payloads.
    logging.disable(logging.CRITICAL)
    try:
        with open(sys.argv[1], encoding="utf-8") as file:
            anyio.run(main, json.load(file))
    except Exception:  # noqa: BLE001 - never echo upstream credentials
        sys.exit("AGP could not relay the filtered MCP server")
