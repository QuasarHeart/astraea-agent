"""需求契约与规划阶段。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from ..config import Settings
from ..context import ContextBuilder, load_prompt
from ..contracts import ModelTurn
from ..models import ModelGateway
from ..observability import Observer
from ..runtime import BudgetExceeded
from ..state import PlanStep, TaskState
from ..tools import ToolContext, ToolDefinition, ToolExecutor, ToolRegistry
from .loop_helpers import append_assistant_turn, append_tool_result

UsageCallback = Callable[[ModelTurn], Awaitable[None]]


class PlanningAgent:
    def __init__(
        self,
        state: TaskState,
        gateway: ModelGateway,
        full_registry: ToolRegistry,
        context: ToolContext,
        settings: Settings,
        observer: Observer,
        usage_callback: UsageCallback,
    ) -> None:
        self.state = state
        self.gateway = gateway
        self.context = context
        self.settings = settings
        self.observer = observer
        self.usage_callback = usage_callback
        self.context_builder = ContextBuilder(settings, gateway.profile)
        self.policy = self.context_builder.policy
        self.registry = ToolRegistry()
        for name in ("read_file", "update_task_state"):
            tool = full_registry.get(name)
            self.registry.register(
                ToolDefinition(tool.name, tool.description, tool.schema, tool.handler, tool.mode)
            )
        self.executor = ToolExecutor(self.registry, settings, observer)

    async def _run(self, prompt_name: str, extra: str, max_calls: int = 2) -> str:
        messages = [
            {"role": "system", "content": self.policy},
            {
                "role": "user",
                "content": f"{load_prompt(prompt_name)}\n\n{extra}",
            },
        ]
        last_text = ""
        for _ in range(max_calls):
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
            await self.usage_callback(turn)
            append_assistant_turn(messages, turn)
            if turn.text:
                last_text = turn.text
            if not turn.tool_calls:
                break
            updated_state = False
            for call in turn.tool_calls[:20]:
                result = await self.executor.execute(call, self.context)
                append_tool_result(messages, result)
                updated_state = updated_state or call.name == "update_task_state"
            if updated_state:
                break
        return last_text

    async def build_contract(self) -> None:
        repository = {
            "entries": len(self.state.repository),
            "version_candidates": [
                entry.path for entry in self.state.repository.values() if entry.version_signals
            ],
            "types": sorted({entry.kind for entry in self.state.repository.values()}),
        }
        await self._run(
            "contract",
            f"原始任务：\n{self.state.instruction}\n\n仓库线索：\n{repository}",
        )
        if not self.state.requirements:
            self.state.add_requirement(
                title="原始任务目标",
                statement=self.state.instruction,
                source="task_instruction",
                status="active",
                acceptance_test="按原始指令完成交付",
                confidence="explicit",
            )
        if not self.state.contract.deliverables:
            self.state.contract.deliverables = ["按原始任务指令生成交付物"]

    async def build_plan(self) -> None:
        await self._run(
            "planning",
            f"原始任务：\n{self.state.instruction}\n\n当前任务状态：\n{self.state.prompt_summary()}",
        )
        if not self.state.plan:
            self.state.plan.append(
                PlanStep(
                    id="s1",
                    title="分析输入并生成交付物",
                    verification="独立验证交付文件、单位、约束和标准",
                )
            )
        for step in self.state.plan[:24]:
            if not step.verification:
                step.verification = "检查产出文件与关键结论"
        if len(self.state.plan) > 24:
            self.state.plan = self.state.plan[:24]
