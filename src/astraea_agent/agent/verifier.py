"""独立只读验证阶段。"""

from __future__ import annotations

from ..config import Settings
from ..context import ContextBuilder, load_prompt
from ..models import ModelGateway
from ..observability import Observer
from ..runtime import BudgetExceeded
from ..state import TaskState
from ..tools import ToolContext, ToolDefinition, ToolExecutor, ToolRegistry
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
    ) -> None:
        self.state = state
        self.gateway = gateway
        self.context = context
        self.settings = settings
        self.observer = observer
        self.registry = ToolRegistry()
        for name in ("inspect_workspace", "read_file"):
            tool = full_registry.get(name)
            self.registry.register(
                ToolDefinition(tool.name, tool.description, tool.schema, tool.handler, tool.mode)
            )
        self.executor = ToolExecutor(self.registry, settings, observer)
        self.prompt = load_prompt("verification")

    async def run(self, execution_summary: str) -> str:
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
                    f"{self.prompt}\n\n原始任务：\n{self.state.instruction}\n\n"
                    f"当前任务状态：\n{self.state.prompt_summary()}\n\n"
                    f"执行摘要：\n{execution_summary}"
                ),
            },
        ]
        report = ""
        for _ in range(4):
            try:
                turn = await self.gateway.call(
                    messages,
                    self.registry.schemas(),
                    self.context.budget,
                    effort="high",
                )
            except BudgetExceeded:
                break
            except Exception as exc:
                self.observer.emit("verification.failed", error=type(exc).__name__)
                return f"验证未完成：{type(exc).__name__}"
            append_assistant_turn(messages, turn)
            if not turn.tool_calls:
                report = turn.text
                break
            for call in turn.tool_calls:
                result = await self.executor.execute(call, self.context)
                append_tool_result(messages, result)
        return report or "验证未产生结论"
