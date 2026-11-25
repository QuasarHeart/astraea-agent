"""Tool execution pipeline: validation, policy, concurrency, receipts."""

from __future__ import annotations

import time

from jsonschema import ValidationError, validate  # type: ignore[import-untyped]

from ..config import Settings
from ..contracts import ToolCall, ToolResult
from ..observability import Observer
from ..ple import TaskCancelled
from ..runtime import BudgetExceeded
from .registry import ToolContext, ToolRegistry


class ToolExecutor:
    def __init__(self, registry: ToolRegistry, settings: Settings, observer: Observer) -> None:
        self.registry = registry
        self.settings = settings
        self.observer = observer

    async def execute(self, call: ToolCall, context: ToolContext) -> ToolResult:
        started = time.monotonic()
        self.observer.audit_event("tool.call", call=call.model_dump())
        try:
            tool = self.registry.get(call.name)
        except ValueError as exc:
            result = ToolResult(tool_call_id=call.id, name=call.name, ok=False, content=str(exc))
            self.observer.audit_event(
                "tool.result", duration_sec=time.monotonic() - started, result=result.model_dump()
            )
            return result

        self.observer.emit("tool.started", tool=call.name, mode=tool.mode)
        try:
            context.tool_budget.consume()
            validate(call.arguments, tool.schema)
            context.budget.ensure_active()
            if tool.mode == "read":
                async with context.read_semaphore:
                    content, metadata = await tool.handler(call.arguments, context)
            elif tool.mode == "write":
                async with context.write_lock:
                    content, metadata = await tool.handler(call.arguments, context)
            else:
                content, metadata = await tool.handler(call.arguments, context)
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
            self.observer.audit_event(
                "tool.result",
                duration_sec=time.monotonic() - started,
                raw_content=raw_content,
                result=result.model_dump(),
            )
            return result
        except TaskCancelled:
            self.observer.audit_event("tool.cancelled", call_id=call.id, tool=call.name)
            raise
        except BudgetExceeded as exc:
            self.observer.audit_event(
                "tool.budget_exceeded", call_id=call.id, tool=call.name, error=str(exc)
            )
            raise
        except ValidationError as exc:
            content = f"Invalid tool arguments: {exc.message}"
            error_name = "ValidationError"
        except Exception as exc:
            content = f"Tool execution failed: {type(exc).__name__}: {exc}"
            error_name = type(exc).__name__
        self.observer.emit("tool.failed", tool=call.name, error=error_name)
        result = ToolResult(tool_call_id=call.id, name=call.name, ok=False, content=content)
        self.observer.audit_event(
            "tool.result", duration_sec=time.monotonic() - started, result=result.model_dump()
        )
        return result
