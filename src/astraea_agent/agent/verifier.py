"""独立只读验证阶段。"""

from __future__ import annotations

import copy
from collections.abc import Awaitable, Callable
from dataclasses import replace

from ..config import Settings
from ..context import ContextBuilder, load_prompt
from ..contracts import ModelTurn
from ..models import ModelGateway
from ..observability import Observer
from ..runtime import BudgetExceeded
from ..state import TaskState
from ..tools import ToolContext, ToolDefinition, ToolExecutor, ToolRegistry
from ..verification import ValidationIssue, format_issues
from .loop_helpers import append_assistant_turn, append_tool_result


class Verifier:
    def __init__(
        self,
        state: TaskState,
        gateway: ModelGateway,
        full_registry: ToolRegistry,
        context: ToolContext,
        settings: Settings,
        observer: Observer,
        usage_callback: Callable[[ModelTurn], Awaitable[None]] | None = None,
    ) -> None:
        self.state = state
        self.gateway = gateway
        self.context = replace(context, state=copy.deepcopy(state))
        self.settings = settings
        self.observer = observer
        self.usage_callback = usage_callback
        self.registry = ToolRegistry()
        for name in ("inspect_workspace", "read_file"):
            tool = full_registry.get(name)
            self.registry.register(
                ToolDefinition(tool.name, tool.description, tool.schema, tool.handler, tool.mode)
            )
        self.executor = ToolExecutor(self.registry, settings, observer)
        self.prompt = load_prompt("verification")
        self.context_builder = ContextBuilder(settings, gateway.profile)

    async def run(self, issues: list[ValidationIssue]) -> str:
        if not self.settings.verification_enabled:
            return "验证未启用"
        self.context.budget.ensure_soft_active()
        messages = [
            {
                "role": "system",
                "content": ContextBuilder(self.settings, self.gateway.profile).policy,
            },
            {
                "role": "user",
                "content": (
                    f"{self.prompt}\n\n干净验证输入：\n{self.state.verification_summary()}\n\n"
                    f"确定性检查：\n{format_issues(issues)}"
                ),
            },
        ]
        report = ""
        for _ in range(4):
            try:
                messages = self.context_builder.compact(self.state, messages)
                turn = await self.gateway.call(
                    messages,
                    self.registry.schemas(),
                    self.context.budget,
                    effort="high",
                    cancel_event=self.context.transport.cancelled,
                )
            except BudgetExceeded:
                break
            except Exception as exc:
                self.observer.emit("verification.failed", error=type(exc).__name__)
                return f"验证未完成：{type(exc).__name__}"
            if self.usage_callback is not None:
                await self.usage_callback(turn)
            append_assistant_turn(messages, turn)
            if not turn.tool_calls:
                report = turn.text
                break
            for call in turn.tool_calls[:20]:
                result = await self.executor.execute(call, self.context)
                append_tool_result(messages, result)
        return report or "验证未产生结论"
