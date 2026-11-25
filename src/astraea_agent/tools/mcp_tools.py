"""MCP meta-tools."""

from __future__ import annotations

import json
from typing import Any

from .registry import ToolContext


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


async def mcp_search(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    tools = ctx.mcp.search(
        str(args.get("query", "")),
        server=args.get("server"),
        limit=max(1, min(int(args.get("limit", 20)), 50)),
    )
    payload = [
        {
            "server": tool.server,
            "name": tool.name,
            "description": tool.description,
            "schema_keys": sorted(tool.schema.get("properties", {})),
        }
        for tool in tools
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2), {"matches": len(payload)}


async def mcp_describe(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    server = str(args["server"])
    names = args.get("names")
    if names is not None:
        if not isinstance(names, list) or not names:
            raise ValueError("names must be a non-empty list")
        tools = ctx.mcp.describe_batch(server, [str(name) for name in names])
        return (
            json.dumps(
                [
                    {
                        "server": tool.server,
                        "name": tool.name,
                        "description": tool.description,
                        "schema": tool.schema,
                    }
                    for tool in tools
                ],
                ensure_ascii=False,
                indent=2,
            ),
            {"server": server, "names": [str(name) for name in names]},
        )
    tool = ctx.mcp.describe(server, str(args["name"]))
    return (
        json.dumps(
            {
                "server": tool.server,
                "name": tool.name,
                "description": tool.description,
                "schema": tool.schema,
            },
            ensure_ascii=False,
            indent=2,
        ),
        {"server": tool.server, "name": tool.name},
    )


async def mcp_call(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    arguments = args.get("arguments", {})
    if not isinstance(arguments, dict):
        raise ValueError("arguments must be an object")
    content = await ctx.mcp.call_tool(str(args["server"]), str(args["name"]), arguments)
    return content, {"server": args["server"], "name": args["name"]}


MCP_SEARCH_SCHEMA = _schema(
    {
        "query": {"type": "string", "default": ""},
        "server": {"type": "string"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
    },
    [],
)
MCP_DESCRIBE_SCHEMA = _schema(
    {
        "server": {"type": "string"},
        "name": {"type": "string"},
        "names": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20},
    },
    ["server"],
)
MCP_CALL_SCHEMA = _schema(
    {
        "server": {"type": "string"},
        "name": {"type": "string"},
        "arguments": {"type": "object", "default": {}},
    },
    ["server", "name"],
)
