"""Requirement contract and planning stages."""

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
from .loop_helpers import (
    MAX_TOOL_CALLS_PER_TURN,
    append_assistant_turn,
    append_skipped_tool_results,
    append_tool_result,
    execute_tool_calls,
)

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
            tools = self.registry.schemas()
            try:
                messages = self.context_builder.compact(self.state, messages, tools=tools)
                turn = await self.gateway.call(
                    messages,
                    tools,
                    self.context.budget,
                    effort="high",
                    cancel_event=self.context.transport.cancelled,
                )
            except BudgetExceeded:
                break
            self.context_builder.note_usage(turn.usage.input_tokens)
            await self.usage_callback(turn)
            if turn.finish_reason in {"length", "max_tokens"}:
                if turn.text:
                    messages.append({"role": "assistant", "content": turn.text})
                break
            append_assistant_turn(messages, turn)
            if turn.text:
                last_text = turn.text
            if not turn.tool_calls:
                break
            executable = turn.tool_calls[:MAX_TOOL_CALLS_PER_TURN]
            results = await execute_tool_calls(
                executable, self.executor, self.context, self.registry
            )
            updated_state = False
            for call, result in zip(executable, results, strict=True):
                append_tool_result(messages, result)
                updated_state = updated_state or call.name == "update_task_state"
            if len(turn.tool_calls) > len(executable):
                append_skipped_tool_results(
                    messages,
                    turn.tool_calls[len(executable) :],
                    f"At most {MAX_TOOL_CALLS_PER_TURN} tool calls/turn; batch your calls",
                )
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
            f"Original task:\n{self.state.instruction}\n\nRepository clues:\n{repository}",
        )
        if not self.state.requirements:
            self.state.add_requirement(
                title="Original task objective",
                statement=self.state.instruction,
                source="task_instruction",
                status="active",
                acceptance_test="Complete the delivery per the original instruction",
                confidence="explicit",
            )
        if not self.state.contract.deliverables:
            self.state.contract.deliverables = [
                "Produce deliverables per the original task instruction"
            ]

    async def build_plan(self) -> None:
        await self._run(
            "planning",
            (
                f"Original task:\n{self.state.instruction}\n\n"
                f"Current task state:\n{self.state.prompt_summary()}"
            ),
        )
        if not self.state.plan:
            self.state.plan.append(
                PlanStep(
                    id="s1",
                    title="Analyze inputs and produce deliverables",
                    verification="Verify deliverables, units, constraints, standards",
                )
            )
        for step in self.state.plan[:24]:
            if not step.verification:
                step.verification = "Check output files and key conclusions"
        if len(self.state.plan) > 24:
            self.state.plan = self.state.plan[:24]
