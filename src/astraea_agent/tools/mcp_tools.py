"""MCP meta-tools."""

from __future__ import annotations

import json
from typing import Any

from jsonschema import SchemaError, ValidationError, validate

from ..mcp import MCPTool, MCPToolCallError
from .registry import ToolContext, ToolDefinition, ToolRegistry


def _stage_tools(ctx: ToolContext, tools: list[MCPTool]) -> None:
    if ctx.mcp_read_only_only:
        ctx.mcp_pending_tools = []
        return
    pending = {(tool.server, tool.name): tool for tool in (ctx.mcp_pending_tools or [])}
    pending.update({(tool.server, tool.name): tool for tool in tools})
    ctx.mcp_pending_tools = list(pending.values())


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
    _stage_tools(ctx, tools)
    payload = [
        {
            "server": tool.server,
            "name": tool.name,
            "model_tool_name": ctx.mcp.model_tool_name(tool.server, tool.name),
            "description": tool.description,
            "schema_keys": sorted(tool.schema.get("properties", {})),
            "read_only_hint": tool.read_only_hint,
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
        _stage_tools(ctx, tools)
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
    _stage_tools(ctx, [tool])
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
    outcome = await ctx.mcp.call_tool_result(
        str(args["server"]),
        str(args["name"]),
        arguments,
        call_id=str(args.get("_tool_call_id", "")) or None,
    )
    if not outcome.ok:
        raise MCPToolCallError(outcome.content, outcome.receipt)
    return outcome.content, {"mcp_receipt": outcome.receipt}


def register_exposed_mcp_tools(
    registry: ToolRegistry, context: ToolContext, *, read_only_only: bool = False
) -> None:
    """Register only MCP tools explicitly discovered for the next model request."""
    remote_tools = context.mcp_exposed_tools
    if context.mcp_pending_tools is not None:
        remote_tools = context.mcp_pending_tools
        context.mcp_exposed_tools = remote_tools
        context.mcp_pending_tools = None
    schema_tokens_used = 0
    for remote in remote_tools:
        if read_only_only and not remote.read_only_hint:
            continue
        model_name = context.mcp.model_tool_name(remote.server, remote.name)
        if model_name in registry.names():
            continue

        async def invoke(
            arguments: dict[str, Any],
            ctx: ToolContext,
            tool: Any = remote,
        ) -> tuple[str, dict[str, Any]]:
            call_id = str(arguments.pop("_tool_call_id", "")) or None
            try:
                validate(arguments, tool.schema)
            except (SchemaError, ValidationError) as exc:
                receipt = {
                    "call_id": call_id,
                    "server": tool.server,
                    "name": tool.name,
                    "outcome": "rejected",
                    "error": str(exc)[:500],
                }
                ctx.mcp.call_ledger.append(receipt)
                raise MCPToolCallError("Invalid MCP tool arguments", receipt) from exc
            outcome = await ctx.mcp.call_tool_result(
                tool.server, tool.name, arguments, call_id=call_id
            )
            if not outcome.ok:
                raise MCPToolCallError(outcome.content, outcome.receipt)
            return outcome.content, {"mcp_receipt": outcome.receipt}

        exposed_schema = remote.schema
        try:
            from jsonschema import Draft202012Validator

            from ..context import estimate_request_tokens

            Draft202012Validator.check_schema(exposed_schema)
            schema_tokens = estimate_request_tokens(
                [],
                [
                    {
                        "type": "function",
                        "function": {
                            "name": model_name,
                            "description": remote.description,
                            "parameters": exposed_schema,
                        },
                    }
                ],
            )
            if (
                context.mcp.max_tool_schema_tokens > 0
                and schema_tokens_used + schema_tokens > context.mcp.max_tool_schema_tokens
            ):
                continue
            schema_tokens_used += schema_tokens
        except Exception:
            # A broken remote schema must never be advertised as an executable tool.
            continue

        registry.register(
            ToolDefinition(
                name=model_name,
                description=f"MCP {remote.server}/{remote.name}: {remote.description}",
                schema=exposed_schema,
                handler=invoke,
                # Server annotations are advisory, so do not use them as a
                # concurrency/safety classification.
                mode="write",
            )
        )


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
