"""MCP Streamable HTTP client."""

from __future__ import annotations

import base64
import json
import uuid
from dataclasses import dataclass
from typing import Any

from ..contracts import MCPServer
from ..observability import Observer
from ..ple import PLETransport
from ..security import MCPURLPolicy


@dataclass(frozen=True, slots=True)
class MCPTool:
    server: str
    name: str
    description: str
    schema: dict[str, Any]
    sha256: str = ""


class MCPError(RuntimeError):
    """MCP protocol or call failure."""


class MCPClient:
    def __init__(self, transport: PLETransport, observer: Observer) -> None:
        self.transport = transport
        self.observer = observer
        self.url_policy = MCPURLPolicy([])
        self._servers: dict[str, MCPServer] = {}
        self._session_ids: dict[str, str] = {}
        self._versions: dict[str, str] = {}
        self._tools: dict[str, list[MCPTool]] = {}
        self.write_ledger: list[dict[str, Any]] = []

    async def initialize(self, servers: list[MCPServer]) -> None:
        self._servers = {server.name: server for server in servers}
        self.url_policy = MCPURLPolicy([(server.name, server.url) for server in servers])
        for server in servers:
            response = await self._rpc(
                server.name,
                "initialize",
                {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "astraea-agent", "version": "0.1.0"},
                },
            )
            session_id = self._header(response, "mcp-session-id")
            version = self._header(response, "mcp-protocol-version")
            if session_id:
                self._session_ids[server.name] = session_id
            if version:
                self._versions[server.name] = version
            await self._rpc(server.name, "notifications/initialized", {}, notification=True)
            self._tools[server.name] = await self._list_tools(server.name)
            self.observer.emit(
                "mcp.initialized", server=server.name, tools=len(self._tools[server.name])
            )

    @staticmethod
    def _header(response: dict[str, Any], name: str) -> str | None:
        headers = response.get("headers") or {}
        for key, value in headers.items():
            if key.lower() == name:
                return str(value)
        return None

    @staticmethod
    def _parse_sse(text: str, request_id: str) -> dict[str, Any] | None:
        data_lines: list[str] = []

        def consider(payload: str) -> dict[str, Any] | None:
            if payload == "[DONE]":
                return None
            try:
                value = json.loads(payload)
            except json.JSONDecodeError:
                return None
            if isinstance(value, dict) and value.get("id") == request_id:
                return value
            return None

        for line in text.splitlines():
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif not line and data_lines:
                payload = "\n".join(data_lines)
                data_lines.clear()
                matched = consider(payload)
                if matched is not None:
                    return matched
        if data_lines:
            return consider("\n".join(data_lines))
        return None

    async def _rpc(
        self,
        server_name: str,
        method: str,
        params: dict[str, Any],
        notification: bool = False,
        timeout_sec: float = 120,
    ) -> dict[str, Any]:
        server = self._servers[server_name]
        url = self.url_policy.validate(server_name, server.url)
        request_id = uuid.uuid4().hex
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notification:
            payload["id"] = request_id
        headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        if server_name in self._session_ids:
            headers["Mcp-Session-Id"] = self._session_ids[server_name]
        if server_name in self._versions:
            headers["MCP-Protocol-Version"] = self._versions[server_name]
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.observer.audit_event(
            "mcp.request",
            server=server_name,
            method=method,
            url=url,
            headers=headers,
            payload=payload,
        )
        response = await self.transport.request(
            {
                "type": "http",
                "method": "POST",
                "url": url,
                "headers": headers,
                "body_b64": base64.b64encode(body).decode("ascii"),
            },
            timeout_sec=timeout_sec,
        )
        if not response.get("ok"):
            raise MCPError(str(response.get("error", "MCP HTTP request failed")))
        status = int(response.get("status", 0))
        if status >= 400:
            raise MCPError(f"MCP HTTP status {status}")
        raw = base64.b64decode(response.get("body_b64", ""))
        text = raw.decode("utf-8", errors="replace")
        self.observer.audit_event(
            "mcp.response",
            server=server_name,
            method=method,
            status=status,
            headers=response.get("headers", {}),
            body=text,
        )
        if notification or status == 202:
            return response
        content_type = self._header(response, "content-type") or ""
        if "text/event-stream" in content_type:
            message = self._parse_sse(text, request_id)
        else:
            try:
                message = json.loads(text)
            except json.JSONDecodeError as exc:
                raise MCPError("MCP response is not valid JSON") from exc
        if not isinstance(message, dict):
            raise MCPError("MCP response is not a JSON object")
        if message.get("id") not in {None, request_id}:
            raise MCPError("MCP response ID mismatch")
        if "error" in message:
            raise MCPError(f"MCP error: {message['error']}")
        return {**response, "rpc_result": message.get("result", {})}

    async def _list_tools(self, server_name: str) -> list[MCPTool]:
        tools: list[MCPTool] = []
        cursor: str | None = None
        for _ in range(100):
            params = {"cursor": cursor} if cursor else {}
            response = await self._rpc(server_name, "tools/list", params)
            result = response.get("rpc_result", {})
            for item in result.get("tools", []):
                if not isinstance(item, dict) or not item.get("name"):
                    continue
                schema = item.get("inputSchema") or {"type": "object", "properties": {}}
                tools.append(
                    MCPTool(
                        server=server_name,
                        name=str(item["name"]),
                        description=str(item.get("description", ""))[:4000],
                        schema=schema,
                    )
                )
            cursor = result.get("nextCursor")
            if not cursor:
                break
        return tools

    def search(self, query: str, server: str | None = None, limit: int = 20) -> list[MCPTool]:
        raw_terms = [
            term.strip().lower() for term in query.replace("_", " ").split() if term.strip()
        ]
        terms = [term for term in raw_terms if term]
        candidates = [
            tool
            for name, tools in self._tools.items()
            if server is None or name == server
            for tool in tools
        ]
        scored = []
        for tool in candidates:
            name_text = tool.name.lower().replace("_", " ")
            text = f"{name_text} {tool.description.lower()}"
            score = sum(1 for term in terms if term in text)
            # Fuzzy fall-back: every underscore token of a query term may
            # match a name token (handles mail vs email style variants).
            if terms and score == 0:
                name_tokens = [part for part in tool.name.lower().split("_") if part]
                score = sum(
                    1
                    for term in terms
                    if any(tok.startswith(term) or term in tok for tok in name_tokens)
                )
            if score or not terms:
                scored.append((score, tool))
        scored.sort(key=lambda item: (-item[0], item[1].server, item[1].name))
        return [tool for _, tool in scored[:limit]]

    def domain_summary(self) -> str:
        if not self._tools:
            return "No MCP servers initialized."
        lines: list[str] = []
        for server in sorted(self._tools):
            tools = self._tools[server]
            prefixes: dict[str, int] = {}
            for tool in tools:
                prefix = tool.name.split("_", 1)[0] if "_" in tool.name else tool.name
                prefixes[prefix] = prefixes.get(prefix, 0) + 1
            prefix_text = ", ".join(f"{name}:{count}" for name, count in sorted(prefixes.items()))
            lines.append(f"- {server}: {len(tools)} tools ({prefix_text})")
        return "MCP application map:\n" + "\n".join(lines)

    def describe_batch(self, server: str, names: list[str]) -> list[MCPTool]:
        return [self.describe(server, name) for name in names]

    def describe(self, server: str, name: str) -> MCPTool:
        for tool in self._tools.get(server, []):
            if tool.name == name:
                return tool
        raise MCPError(f"MCP tool not found: {server}/{name}")

    async def call_tool(self, server: str, name: str, arguments: dict[str, Any]) -> str:
        self.describe(server, name)
        try:
            response = await self._rpc(server, "tools/call", {"name": name, "arguments": arguments})
        except Exception as exc:
            self.write_ledger.append(
                {
                    "server": server,
                    "name": name,
                    "ok": False,
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                }
            )
            raise
        result = response.get("rpc_result", {})
        if result.get("isError"):
            self.write_ledger.append(
                {"server": server, "name": name, "ok": False, "error": "isError"}
            )
            return f"MCP tool returned an error: {json.dumps(result, ensure_ascii=False)[:12000]}"
        self.write_ledger.append({"server": server, "name": name, "ok": True})
        content = result.get("content", [])
        parts: list[str] = []
        for item in content if isinstance(content, list) else []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, dict):
                parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(parts) or json.dumps(result, ensure_ascii=False)
