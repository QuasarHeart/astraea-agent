"""工具执行管道：校验、策略、并发、回执。"""

from __future__ import annotations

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
        try:
            tool = self.registry.get(call.name)
        except ValueError as exc:
            return ToolResult(tool_call_id=call.id, name=call.name, ok=False, content=str(exc))

        context.tool_budget.consume()
        self.observer.emit("tool.started", tool=call.name, mode=tool.mode)
        try:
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
            if len(content) > self.settings.max_tool_output_chars:
                content = content[: self.settings.max_tool_output_chars] + "\n...[输出已截断]"
                metadata = {**metadata, "truncated": True}
            self.observer.emit("tool.completed", tool=call.name, ok=True, metadata=metadata)
            return ToolResult(
                tool_call_id=call.id,
                name=call.name,
                ok=True,
                content=content,
                metadata=metadata,
            )
        except TaskCancelled:
            raise
        except BudgetExceeded:
            raise
        except ValidationError as exc:
            content = f"工具参数不合法: {exc.message}"
            error_name = "ValidationError"
        except Exception as exc:
            content = f"工具执行失败: {type(exc).__name__}: {exc}"
            error_name = type(exc).__name__
        self.observer.emit("tool.failed", tool=call.name, error=error_name)
        return ToolResult(tool_call_id=call.id, name=call.name, ok=False, content=content)
