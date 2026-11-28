"""Tool execution pipeline: validation, policy, concurrency, receipts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from typing import Any

from jsonschema import ValidationError, validate  # type: ignore[import-untyped]

from ..config import Settings
from ..contracts import ToolCall, ToolResult
from ..mcp import MCPToolCallError
from ..observability import Observer
from ..ple import TaskCancelled
from ..runtime import BudgetExceeded
from ..structured import StructuredOutputError, normalize_optional_nulls, schema_error_details
from .registry import ToolContext, ToolDefinition, ToolRegistry

_STATE_OPERATION_HINTS = {
    name: (
        f"{name} is a task-state operation, not a tool. Retry through "
        f"update_task_state with {{\"operations\":[{{\"op\":\"{name}\",...}}]}}."
    )
    for name in (
        "set_goal",
        "set_contract",
        "upsert_requirement",
        "set_requirement_status",
        "upsert_plan",
        "add_constraint",
        "add_evidence",
        "add_standard",
        "add_calculation",
        "add_decision",
        "add_open_question",
        "add_lesson",
        "register_delivery",
    )
}


def _idempotency_key(call: ToolCall) -> str:
    payload = {"name": call.name, "arguments": call.arguments}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_idempotent(
    call: ToolCall, tool: ToolDefinition, enabled: bool
) -> bool:
    return (
        enabled
        and tool.mode == "write"
        and call.name == "write_file"
        and not bool(call.arguments.get("append", False))
    )


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, settings: Settings, observer: Observer) -> None:
        self.registry = registry
        self.settings = settings
        self.observer = observer

    async def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
        started = time.monotonic()
        self.observer.audit_event("tool.call", call=call.model_dump())
        if getattr(context, "mcp_read_only_only", False) and call.name.startswith("mcp__"):
            result = ToolResult(
                tool_call_id=call.id,
                name=call.name,
                ok=False,
                content="Remote MCP tool execution is disabled for read-only verification",
            )
            self.observer.audit_event(
                "tool.result", duration_sec=time.monotonic() - started, result=result.model_dump()
            )
            return result
        try:
            tool = self.registry.get(call.name)
        except ValueError as exc:
            message = str(exc)
            hint = _STATE_OPERATION_HINTS.get(call.name)
            if hint:
                message = f"{message}. {hint}"
            result = ToolResult(tool_call_id=call.id, name=call.name, ok=False, content=message)
            self.observer.audit_event(
                "tool.result", duration_sec=time.monotonic() - started, result=result.model_dump()
            )
            return result

        self.observer.emit("tool.started", tool=call.name, mode=tool.mode)
        metadata: dict[str, Any] = {}
        idempotency_lock: asyncio.Lock | None = None
        try:
            idempotency_key = _idempotency_key(call)
            idempotent = _is_idempotent(call, tool, self.settings.idempotency_enabled)
            if idempotent:
                lock = context.idempotency_locks.setdefault(idempotency_key, asyncio.Lock())
                await lock.acquire()
                idempotency_lock = lock
                cached = context.idempotency_cache.get(idempotency_key)
                if cached is not None:
                    self.observer.audit_event(
                        "tool.idempotent_replay",
                        call_id=call.id,
                        tool=call.name,
                        key=idempotency_key[:16],
                    )
                    if idempotency_lock is not None:
                        idempotency_lock.release()
                        idempotency_lock = None
                    return ToolResult(
                        tool_call_id=call.id,
                        name=cached.name,
                        ok=cached.ok,
                        content=cached.content,
                        metadata={**cached.metadata, "idempotent_replay": True},
                    )
            context.tool_budget.consume()
            if self.settings.idempotency_enabled and tool.mode != "read":
                # Only immediately repeated non-append overwrites are replayable.
                # Any intervening mutation invalidates the previous receipt.
                context.idempotency_cache.clear()
            arguments = dict(call.arguments)
            if call.name == "update_task_state" and "operations" not in arguments:
                legacy = arguments.get("update")
                if isinstance(legacy, dict) and "operations" in legacy:
                    arguments = {"operations": legacy["operations"]}
            arguments, omitted_optional_nulls = normalize_optional_nulls(
                arguments, tool.schema
            )
            # Dynamically registered MCP definitions carry the remote tool's exact
            # schema; enforce it locally before any HTTP side effect.
            validate(arguments, tool.schema)
            if call.name.startswith("mcp__"):
                arguments["_tool_call_id"] = call.id
            context.budget.ensure_active()
            if tool.mode == "read":
                async with context.read_semaphore:
                    content, metadata = await tool.handler(arguments, context)
            elif tool.mode == "write":
                async with context.write_lock:
                    content, metadata = await tool.handler(arguments, context)
            else:
                content, metadata = await tool.handler(arguments, context)
            if omitted_optional_nulls:
                metadata = {
                    **metadata,
                    "optional_nulls_omitted": omitted_optional_nulls,
                }
            raw_content = content
            if len(content) > self.settings.max_tool_output_chars:
                limit = self.settings.max_tool_output_chars
                if limit < 1000:
                    content = content[:limit] + "\n...[output truncated]"
                else:
                    head_len = int(limit * 0.35)
                    tail_len = limit - head_len - 64
                    notice = f"head {head_len} + tail {tail_len} of {len(content)}"
                    content = (
                        content[:head_len]
                        + f"\n...[output truncated, showing {notice} chars]\n"
                        + (content[-tail_len:] if tail_len > 0 else "")
                    )
                metadata = {**metadata, "truncated": True}
            self.observer.emit("tool.completed", tool=call.name, ok=True, metadata=metadata)
            result = ToolResult(
                tool_call_id=call.id,
                name=call.name,
                ok=True,
                content=content,
                metadata=metadata,
            )
            if idempotent:
                context.idempotency_cache[idempotency_key] = result
            self.observer.audit_event(
                "tool.result",
                duration_sec=time.monotonic() - started,
                raw_content=raw_content,
                result=result.model_dump(),
            )
            if idempotency_lock is not None:
                idempotency_lock.release()
                idempotency_lock = None
            return result
        except TaskCancelled:
            if idempotency_lock is not None:
                idempotency_lock.release()
            self.observer.audit_event("tool.cancelled", call_id=call.id, tool=call.name)
            raise
        except BudgetExceeded as exc:
            if idempotency_lock is not None:
                idempotency_lock.release()
            self.observer.audit_event(
                "tool.budget_exceeded", call_id=call.id, tool=call.name, error=str(exc)
            )
            raise
        except ValidationError as exc:
            details = schema_error_details(exc)
            content = (
                f"INVALID_TOOL_ARGUMENTS [{details['error_category']}]: {exc.message} "
                f"(path={details['schema_path']}). Correct the indicated field and retry."
            )
            metadata = details
            error_name = "SCHEMA_VALIDATION"
        except StructuredOutputError as exc:
            content = f"INVALID_STRUCTURED_INPUT [{exc.category}]: {exc}"
            metadata = {
                "error_category": exc.category,
                "schema_path": exc.path or "<root>",
                "retryable": True,
            }
            error_name = exc.category
        except MCPToolCallError as exc:
            content = f"Tool execution failed: {type(exc).__name__}: {exc}"
            error_name = type(exc).__name__
            metadata = {"mcp_receipt": exc.receipt}
        except Exception as exc:
            content = f"Tool execution failed: {type(exc).__name__}: {exc}"
            error_name = type(exc).__name__
            metadata = getattr(exc, "tool_metadata", {})
        if idempotency_lock is not None:
            idempotency_lock.release()
        self.observer.emit("tool.failed", tool=call.name, error=error_name)
        result = ToolResult(
            tool_call_id=call.id,
            name=call.name,
            ok=False,
            content=content,
            metadata=metadata if isinstance(metadata, dict) else {},
        )
        self.observer.audit_event(
            "tool.result", duration_sec=time.monotonic() - started, result=result.model_dump()
        )
        return result
