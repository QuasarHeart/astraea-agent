"""MCP 初始化、目录、JSON/SSE 响应测试。"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from astraea_agent.contracts import MCPServer
from astraea_agent.mcp import MCPClient
from astraea_agent.observability import Observer


class MCPHTTPTransport:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []

    async def request(
        self, payload: dict[str, Any], timeout_sec: float | None = None
    ) -> dict[str, Any]:
        self.requests.append(payload)
        body = json.loads(base64.b64decode(payload["body_b64"]))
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
                            "properties": {"query": {"type": "string"}},
                        },
                    }
                ]
            }
        elif method == "tools/call":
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


def test_sse_parser_skips_progress_and_notifications() -> None:
    text = (
        'data: {"jsonrpc":"2.0","method":"notifications/progress","params":{}}\n\n'
        'data: {"jsonrpc":"2.0","id":"target","result":{"ok":true}}\n\n'
    )
    message = MCPClient._parse_sse(text, "target")
    assert message is not None
    assert message["id"] == "target"
