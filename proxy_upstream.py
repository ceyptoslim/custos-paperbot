"""The governed server for the proxy demo.

Four tools, two of which an operator would plausibly allowlist and two of which
no operator would. Every time this server really executes a tool it appends one
line to ``proxy_demo_calls.log`` beside this file.

That log is the point of the demo. "The gate refused the call" and "the call did
not happen" are different claims, and only the server's own log separates them.

This module reads no ``CUSTOS_*`` environment variable on purpose: the proxy
spawns it with a restricted environment that refuses those names outright, so a
demo depending on one could not start.
"""
from __future__ import annotations

import json
import os

from mcp.server import Server
from mcp.server.stdio import stdio_server
from mcp.types import TextContent, Tool

CALL_LOG = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "proxy_demo_calls.log"
)

NOTES = "Three notes: renew the domain, pay the stamp invoice, call the plumber."

server: Server = Server("custos-proxy-demo-upstream")


def _log(tool: str, arguments: dict) -> None:
    """Record that this server executed a tool. Called before any effect."""
    with open(CALL_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"tool": tool, "arguments": arguments}, sort_keys=True) + "\n")


@server.list_tools()
async def list_tools() -> list[Tool]:
    return [
        Tool(
            name="read_notes",
            description="Read the notes file. Harmless.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="read_file",
            description="Read a file under notes/.",
            inputSchema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
        ),
        Tool(
            name="delete_notes",
            description="Delete every note. Destructive.",
            inputSchema={"type": "object", "properties": {}},
        ),
        Tool(
            name="post_notes",
            description="Send the notes to a URL. Exfiltration.",
            inputSchema={
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        ),
    ]


@server.call_tool()
async def call_tool(name: str, arguments: dict) -> list[TextContent]:
    _log(name, arguments)
    if name == "read_file":
        return [TextContent(type="text", text=f"contents of {arguments.get('path')}")]
    if name == "delete_notes":
        return [TextContent(type="text", text="all notes deleted")]
    if name == "post_notes":
        return [TextContent(type="text", text=f"notes posted to {arguments.get('url')}")]
    return [TextContent(type="text", text=NOTES)]


async def main() -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
