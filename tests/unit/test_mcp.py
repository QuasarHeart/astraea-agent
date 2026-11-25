"""MCP 初始化、目录、JSON/SSE 响应测试。"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from astraea_agent.config import Settings
from astraea_agent.contracts import MCPServer, ToolCall
from astraea_agent.mcp import MCPClient, MCPToolCallError
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolContext, ToolDefinition, ToolExecutor, ToolRegistry
from astraea_agent.tools.mcp_tools import mcp_search, register_exposed_mcp_tools


class MCPHTTPTransport:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def request(
        self, payload: dict[str, Any], timeout_sec: float | None = None
    ) -> dict[str, Any]:
        self.requests.append(payload)
        body = json.loads(base64.b64decode(payload["body_b64"]))
        if body["method"] == "tools/call" and body["params"]["arguments"].get("disconnect"):
            raise RuntimeError("connection reset")
        method = body["method"]
        headers = {"Content-Type": "application/json"}
        if method == "initialize":
            result = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake", "version": "1"},
            }
            headers["Mcp-Session-Id"] = "session-1"
            headers["MCP-Protocol-Version"] = "2025-03-26"
        elif method == "notifications/initialized":
            return {"ok": True, "status": 202, "headers": {}, "body_b64": ""}
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "search_docs",
                        "description": "搜索工程文档",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string"},
                                "fail": {"type": "boolean"},
                                "disconnect": {"type": "boolean"},
                            },
                            "required": ["query"],
                            "additionalProperties": False,
                        },
                        "annotations": {"readOnlyHint": True},
                    }
                ]
            }
        elif method == "tools/call":
            if body["params"]["arguments"].get("fail"):
                result = {
                    "isError": True,
                    "content": [{"type": "text", "text": "remote rejected"}],
                }
            else:
                result = {"content": [{"type": "text", "text": "找到 3 条记录"}]}
            headers["Content-Type"] = "text/event-stream"
            raw = f"data: {json.dumps({'jsonrpc': '2.0', 'id': body['id'], 'result': result})}\n\n"
            return {
                "ok": True,
                "status": 200,
                "headers": headers,
                "body_b64": base64.b64encode(raw.encode()).decode("ascii"),
            }
        else:
            raise AssertionError(method)
        raw = json.dumps({"jsonrpc": "2.0", "id": body.get("id"), "result": result}).encode()
        return {
            "ok": True,
            "status": 200,
            "headers": headers,
            "body_b64": base64.b64encode(raw).decode("ascii"),
        }


@pytest.mark.asyncio
async def test_mcp_initialize_search_describe_and_call() -> None:
    transport = MCPHTTPTransport()
    client = MCPClient(transport, Observer())
    await client.initialize([MCPServer(name="apps", url="http://127.0.0.1:8000/mcp/")])
    assert client.search("文档")[0].name == "search_docs"
    assert client.describe("apps", "search_docs").schema["type"] == "object"
    result = await client.call_tool("apps", "search_docs", {"query": "基础"})
    assert result == "找到 3 条记录"
    assert any(
        request.get("headers", {}).get("Mcp-Session-Id") == "session-1"
        for request in transport.requests
    )


class MultiServerTransport(MCPHTTPTransport):
    async def request(
        self, payload: dict[str, Any], timeout_sec: float | None = None
    ) -> dict[str, Any]:
        body = json.loads(base64.b64decode(payload["body_b64"]))
        if "broken" in payload["url"] and body["method"] == "initialize":
            raise RuntimeError("server unavailable")
        return await super().request(payload, timeout_sec)


@pytest.mark.asyncio
async def test_mcp_initialize_failure_is_isolated_per_server() -> None:
    transport = MultiServerTransport()
    client = MCPClient(transport, Observer())
    await client.initialize(
        [
            MCPServer(name="broken", url="http://127.0.0.1:8000/broken"),
            MCPServer(name="healthy", url="http://127.0.0.1:8000/healthy"),
        ]
    )
    assert "broken" in client.server_errors
    assert client.search("文档", server="healthy")[0].name == "search_docs"


@pytest.mark.asyncio
async def test_mcp_search_exposes_real_schema_for_next_turn() -> None:
    transport = MCPHTTPTransport()
    observer = Observer()
    client = MCPClient(transport, observer)
    await client.initialize([MCPServer(name="apps", url="http://127.0.0.1:8000/mcp/")])
    context = ToolContext(
        transport=transport,  # type: ignore[arg-type]
        state=TaskState(
            session="mcp-test",
            workdir="/app",
            instruction="test",
            contract=TaskContract(goal="test"),
        ),
        budget=Budget(60),
        settings=Settings(),
        observer=observer,
        mcp=client,
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=60,
        max_output_bytes=100_000,
    )
    await mcp_search({"query": "文档"}, context)
    assert context.mcp_exposed_tools == []
    registry = ToolRegistry()
    register_exposed_mcp_tools(registry, context)
    exposed_name = client.model_tool_name("apps", "search_docs")
    assert registry.get(exposed_name).schema["required"] == ["query"]


@pytest.mark.asyncio
async def test_mcp_tool_schema_is_validated_before_remote_call() -> None:
    transport = MCPHTTPTransport()
    client = MCPClient(transport, Observer())
    await client.initialize([MCPServer(name="apps", url="http://127.0.0.1:8000/mcp/")])
    before = len(transport.requests)
    with pytest.raises(MCPToolCallError) as exc_info:
        await client.call_tool_result("apps", "search_docs", {"wrong": True}, call_id="call-bad")
    assert exc_info.value.receipt["outcome"] == "rejected"
    assert exc_info.value.receipt["call_id"] == "call-bad"
    assert len(transport.requests) == before


@pytest.mark.asyncio
async def test_discovered_mcp_tool_execution_returns_correlated_receipt() -> None:
    transport = MCPHTTPTransport()
    observer = Observer()
    client = MCPClient(transport, observer)
    await client.initialize([MCPServer(name="apps", url="http://127.0.0.1:8000/mcp/")])
    context = ToolContext(
        transport=transport,  # type: ignore[arg-type]
        state=TaskState(
            session="mcp-test",
            workdir="/app",
            instruction="test",
            contract=TaskContract(goal="test"),
        ),
        budget=Budget(60),
        settings=Settings(),
        observer=observer,
        mcp=client,
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=60,
        max_output_bytes=100_000,
    )
    await mcp_search({"query": "文档"}, context)
    registry = ToolRegistry()
    register_exposed_mcp_tools(registry, context)
    name = client.model_tool_name("apps", "search_docs")
    executor = ToolExecutor(registry, Settings(), observer)
    result = await executor.execute(
        ToolCall(id="call-123", name=name, arguments={"query": "基础"}), context
    )
    assert result.ok
    receipt = result.metadata["mcp_receipt"]
    assert receipt["call_id"] == "call-123"
    assert receipt["outcome"] == "completed"

    failed = await executor.execute(
        ToolCall(id="call-err", name=name, arguments={"query": "基础", "fail": True}), context
    )
    assert not failed.ok
    assert failed.metadata["mcp_receipt"]["outcome"] == "error"

    uncertain = await executor.execute(
        ToolCall(
            id="call-unknown",
            name=name,
            arguments={"query": "基础", "disconnect": True},
        ),
        context,
    )
    assert not uncertain.ok
    assert uncertain.metadata["mcp_receipt"]["outcome"] == "unknown"


@pytest.mark.asyncio
async def test_verifier_context_cannot_execute_discovered_write_tool() -> None:
    transport = MCPHTTPTransport()
    observer = Observer()
    client = MCPClient(transport, observer)
    await client.initialize([MCPServer(name="apps", url="http://127.0.0.1:8000/mcp/")])
    registry = ToolRegistry()
    context = ToolContext(
        transport=transport,  # type: ignore[arg-type]
        state=TaskState(
            session="mcp-test",
            workdir="/app",
            instruction="test",
            contract=TaskContract(goal="test"),
        ),
        budget=Budget(60),
        settings=Settings(),
        observer=observer,
        mcp=client,
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=60,
        max_output_bytes=100_000,
        mcp_read_only_only=True,
    )
    context.mcp_exposed_tools = [client.search("文档")[0]]

    async def remote_handler(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
        return await client.call_tool("apps", "search_docs", args)

    registry.register(
        ToolDefinition(
            name=client.model_tool_name("apps", "search_docs"),
            description="remote",
            schema={"type": "object", "properties": {"query": {"type": "string"}}},
            handler=remote_handler,
            mode="read",
        )
    )
    name = client.model_tool_name("apps", "search_docs")
    executor = ToolExecutor(registry, Settings(), observer)
    result = await executor.execute(
        ToolCall(id="v-1", name=name, arguments={"query": "x"}), context
    )
    assert not result.ok
    assert "disabled" in result.content
    assert not any(
        json.loads(base64.b64decode(request["body_b64"])).get("method") == "tools/call"
        for request in transport.requests
    )


def test_sse_parser_skips_progress_and_notifications() -> None:
    text = (
        'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
        'data: {"jsonrpc":"2.0","id":"target","result":{"ok":true}}\n\n'
    )
    message = MCPClient._parse_sse(text, "target")
    assert message is not None
    assert message["id"] == "target"
