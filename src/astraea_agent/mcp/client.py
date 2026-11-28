"""MCP Streamable HTTP client."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any

from jsonschema import SchemaError, ValidationError, validate

from ..contracts import MCPServer
from ..observability import Observer
from ..ple import PLETransport, TaskCancelled
from ..security import MCPURLPolicy


@dataclass(frozen=True, slots=True)
class MCPTool:
    server: str
    name: str
    description: str
    schema: dict[str, Any]
    sha256: str = ""
    read_only_hint: bool = False


@dataclass(frozen=True, slots=True)
class MCPCallOutcome:
    content: str
    ok: bool
    receipt: dict[str, Any]


class MCPError(RuntimeError):
    """MCP protocol or call failure."""


class MCPToolCallError(MCPError):
    """MCP tool failure with a machine-readable execution receipt."""

    def __init__(self, message: str, receipt: dict[str, Any]) -> None:
        super().__init__(message)
        self.receipt = receipt


class MCPClient:
    def __init__(self, transport: PLETransport, observer: Observer) -> None:
        self.transport = transport
        self.observer = observer
        self.url_policy = MCPURLPolicy([])
        self._servers: dict[str, MCPServer] = {}
        self._session_ids: dict[str, str] = {}
        self._versions: dict[str, str] = {}
        self._tools: dict[str, list[MCPTool]] = {}
        self._server_errors: dict[str, str] = {}
        self.max_tool_schema_tokens = 0
        self.call_ledger: list[dict[str, Any]] = []
        # Backward-compatible alias; entries now cover every MCP call.
        self.write_ledger = self.call_ledger

    def set_schema_token_limit(self, token_limit: int) -> None:
        self.max_tool_schema_tokens = max(0, token_limit)

    @property
    def has_tools(self) -> bool:
        return any(self._tools.values())

    async def initialize(self, servers: list[MCPServer]) -> None:
        self._servers = {server.name: server for server in servers}
        self._session_ids.clear()
        self._versions.clear()
        self._tools.clear()
        self._server_errors.clear()
        self.url_policy = MCPURLPolicy([(server.name, server.url) for server in servers])
        for server in servers:
            try:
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
                self._server_errors.pop(server.name, None)
                self.observer.emit(
                    "mcp.initialized", server=server.name, tools=len(self._tools[server.name])
                )
            except TaskCancelled:
                raise
            except Exception as exc:
                self._tools.pop(server.name, None)
                self._session_ids.pop(server.name, None)
                self._versions.pop(server.name, None)
                error = f"{type(exc).__name__}: {exc}"[:500]
                self._server_errors[server.name] = error
                self.observer.emit("mcp.initialize_failed", server=server.name, error=error)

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
                        read_only_hint=(
                            isinstance(item.get("annotations"), dict)
                            and item["annotations"].get("readOnlyHint") is True
                        ),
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

    @staticmethod
    def model_tool_name(server: str, name: str) -> str:
        """Build a stable function name from a server/tool pair."""

        def encode(component: str) -> str:
            return re.sub(r"[^A-Za-z0-9-]", lambda match: f"_{ord(match.group()):02x}", component)

        raw = f"mcp__{encode(server)}__{encode(name)}"
        safe = raw
        if len(safe) > 64:
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
            safe = f"{safe[:52]}__{digest}"
        return safe

    @property
    def server_errors(self) -> dict[str, str]:
        return dict(self._server_errors)

    def domain_summary(self) -> str:
        if not self._tools:
            if self._server_errors:
                errors = "; ".join(
                    f"{server}: {error}" for server, error in sorted(self._server_errors.items())
                )
                return f"No MCP servers initialized. Unavailable servers: {errors}"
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
        for server, error in sorted(self._server_errors.items()):
            lines.append(f"- {server}: unavailable ({error})")
        return "MCP application map:\n" + "\n".join(lines)

    def describe_batch(self, server: str, names: list[str]) -> list[MCPTool]:
        return [self.describe(server, name) for name in names]

    def describe(self, server: str, name: str) -> MCPTool:
        for tool in self._tools.get(server, []):
            if tool.name == name:
                return tool
        raise MCPError(f"MCP tool not found: {server}/{name}")

    async def call_tool_result(
        self,
        server: str,
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str | None = None,
    ) -> MCPCallOutcome:
        tool = self.describe(server, name)
        argument_digest = hashlib.sha256(
            json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        receipt: dict[str, Any] = {
            "call_id": call_id,
            "server": server,
            "name": name,
            "operation_id": hashlib.sha256(
                f"{call_id or ''}:{server}:{name}:{argument_digest}".encode()
            ).hexdigest(),
            "arguments_sha256": argument_digest,
            "read_only_hint": tool.read_only_hint,
            "outcome": "started",
        }
        try:
            validate(arguments, tool.schema)
        except ValidationError as exc:
            receipt.update(ok=False, outcome="rejected", error=str(exc.message)[:500])
            self.write_ledger.append(receipt)
            raise MCPToolCallError(
                f"Invalid arguments for MCP tool {server}/{name}: {exc.message}", receipt
            ) from exc
        except SchemaError as exc:
            receipt.update(ok=False, outcome="invalid_schema", error=str(exc)[:500])
            self.write_ledger.append(receipt)
            raise MCPToolCallError(
                f"MCP tool schema is invalid for {server}/{name}", receipt
            ) from exc

        self.observer.audit_event("mcp.tool_call", receipt=receipt)
        try:
            response = await self._rpc(server, "tools/call", {"name": name, "arguments": arguments})
        except TaskCancelled:
            receipt.update(ok=False, outcome="cancelled")
            self.write_ledger.append(receipt)
            self.observer.audit_event("mcp.tool_result", receipt=receipt)
            raise
        except Exception as exc:
            # The remote endpoint may have acted before the transport failed. Do not
            # imply that an automatic retry would be safe.
            receipt.update(
                ok=False,
                outcome="unknown",
                error=f"{type(exc).__name__}: {exc}"[:500],
            )
            self.write_ledger.append(receipt)
            self.observer.audit_event("mcp.tool_result", receipt=receipt)
            raise MCPToolCallError(
                f"MCP tool outcome is unknown after {type(exc).__name__}: {exc}", receipt
            ) from exc

        result = response.get("rpc_result", {})
        if result.get("isError"):
            serialized = json.dumps(result, ensure_ascii=False)[:12000]
            content = f"MCP tool returned an error: {serialized}"
            receipt.update(ok=False, outcome="error", error=content[:500])
            self.write_ledger.append(receipt)
            self.observer.audit_event("mcp.tool_result", receipt=receipt)
            return MCPCallOutcome(content=content, ok=False, receipt=receipt)
        parts: list[str] = []
        content_items = result.get("content", [])
        for item in content_items if isinstance(content_items, list) else []:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, dict):
                parts.append(json.dumps(item, ensure_ascii=False))
        content = "\n".join(parts) or json.dumps(result, ensure_ascii=False)
        receipt.update(
            ok=True,
            outcome="completed",
            result_chars=len(content),
            result_sha256=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        )
        self.write_ledger.append(receipt)
        self.observer.audit_event("mcp.tool_result", receipt=receipt)
        return MCPCallOutcome(content=content, ok=True, receipt=receipt)

    async def call_tool(
        self,
        server: str,
        name: str,
        arguments: dict[str, Any],
        *,
        call_id: str | None = None,
    ) -> str:
        outcome = await self.call_tool_result(server, name, arguments, call_id=call_id)
        if not outcome.ok:
            raise MCPToolCallError(outcome.content, outcome.receipt)
        return outcome.content
