"""Requirement contract and planning stages."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable
from typing import Any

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
    append_tool_results_batch,
    execute_tool_calls,
)

UsageCallback = Callable[[ModelTurn], Awaitable[None]]
BudgetCheck = Callable[[], None]

_PLANNING_TIMEOUT_NOTICE = (
    "[Planning timeout] The previous model request stalled before producing a tool call. "
    "Keep the configured reasoning intensity unchanged. Use the evidence already in task "
    "state and call update_task_state now with the minimum useful contract or plan. "
    "Do not reread files or start another broad analysis."
)
_PLANNING_INSPECTION_TOOLS = {
    "survey_repository",
    "read_file",
    "search_workspace",
    "view_image",
    "mcp_search",
    "mcp_describe",
}
_TOOL_CALL_LIMIT_NOTICE = (
    "[Planning pause] The previous turn emitted too many tool calls. Keep the configured "
    "reasoning intensity unchanged and emit one useful tool call now. Do not batch repeated "
    "reads, searches, or state updates."
)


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
        budget_check: BudgetCheck | None = None,
        summary_usage_callback: UsageCallback | None = None,
    ) -> None:
        self.state = state
        self.gateway = gateway
        self.context = context
        self.settings = settings
        self.observer = observer
        self.usage_callback = usage_callback
        self.budget_check = budget_check
        self.context_builder = ContextBuilder(
            settings,
            gateway.profile,
            summary_gateway=gateway,
            summary_usage_callback=summary_usage_callback or usage_callback,
            summary_observer=observer,
        )
        self.policy = self.context_builder.policy
        self._phase_transport_timeouts = 0
        self._phase_started_at = 0.0
        self.registry = ToolRegistry()
        names = [
            "survey_repository",
            "read_file",
            "search_workspace",
            "view_image",
            "update_task_state",
        ]
        if context.mcp.has_tools:
            names.extend(["mcp_search", "mcp_describe"])
        for name in names:
            tool = full_registry.get(name)
            self.registry.register(
                ToolDefinition(tool.name, tool.description, tool.schema, tool.handler, tool.mode)
            )
        self.executor = ToolExecutor(self.registry, settings, observer)

    def _retain_turns(self, messages: list[dict[str, Any]]) -> None:
        """Carry newly generated planning turns into the shared archive."""
        if len(messages) > 2:
            self.state.archive.extend(copy.deepcopy(messages[2:]))

    async def _run(
        self,
        prompt_name: str,
        extra: str,
        max_calls: int = 6,
        messages: list[dict[str, Any]] | None = None,
        phase_deadline: float | None = None,
        history: list[dict[str, Any]] | None = None,
    ) -> tuple[str, list[dict[str, Any]]]:
        if messages is None:
            messages = [
                {
                    "role": "system",
                    "content": self.context_builder.system_prompt(self.registry.schemas()),
                },
                {
                    "role": "user",
                    "content": f"{load_prompt(prompt_name)}\n\n{extra}",
                },
            ]
        else:
            if extra:
                messages.append({"role": "user", "content": extra})
        last_text = ""
        wrote_state = False
        output_recoveries = 0
        read_rounds = 0
        for _ in range(max_calls):
            if self._phase_transport_timeouts >= self.settings.max_transport_timeouts:
                break
            if phase_deadline is not None and asyncio.get_running_loop().time() >= phase_deadline:
                self.observer.audit_event("planning.phase_timeout", prompt=prompt_name)
                break
            tools = self.registry.schemas()
            try:
                request_messages = list(messages)
                if history:
                    request_messages = [
                        *messages[:2],
                        *copy.deepcopy(history),
                        *messages[2:],
                    ]
                await self.context_builder.prepare(
                    self.state,
                    self.context.budget,
                    request_messages,
                    tools=tools,
                    cancel_event=self.context.transport.cancelled,
                )
                request_messages = self.context_builder.compact(
                    self.state, request_messages, tools=tools
                )
                if self.budget_check is not None:
                    self.budget_check()
                turn = await self.gateway.call(
                    request_messages,
                    tools,
                    self.context.budget,
                    effort=self.settings.effort_for_phase(
                        "requirements" if prompt_name == "contract" else "plan"
                    ),
                    cancel_event=self.context.transport.cancelled,
                    retry_timeouts=False,
                )
            except BudgetExceeded:
                break
            self.context_builder.note_usage(turn.usage.input_tokens)
            await self.usage_callback(turn)
            if turn.finish_reason == "transport_timeout":
                self._phase_transport_timeouts += 1
                self.observer.audit_event(
                    "planning.transport_timeout",
                    prompt=prompt_name,
                    timeouts=self._phase_transport_timeouts,
                )
                if self._phase_transport_timeouts >= self.settings.max_transport_timeouts:
                    break
                messages.append({"role": "user", "content": _PLANNING_TIMEOUT_NOTICE})
                continue
            if turn.finish_reason == "tool_call_limit":
                output_recoveries += 1
                if output_recoveries >= self.settings.max_consecutive_output_recoveries:
                    self.observer.audit_event(
                        "planning.output_recovery_limit",
                        reason=turn.finish_reason,
                        recoveries=output_recoveries,
                    )
                    break
                messages.append({"role": "user", "content": _TOOL_CALL_LIMIT_NOTICE})
                self.observer.audit_event(
                    "planning.tool_call_limit_recovery",
                    prompt=prompt_name,
                    recoveries=output_recoveries,
                )
                continue
            if turn.finish_reason in {"length", "max_tokens"}:
                if turn.text:
                    messages.append({"role": "assistant", "content": turn.text})
                output_recoveries += 1
                if output_recoveries >= self.settings.max_consecutive_output_recoveries:
                    self.observer.audit_event(
                        "planning.output_recovery_limit",
                        reason=turn.finish_reason,
                        recoveries=output_recoveries,
                    )
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[Planning pause] The previous turn hit the output limit before "
                            "completing a tool call. Keep the same evidence and emit the next "
                            "required tool call now; do not repeat the analysis or reread files."
                        ),
                    }
                )
                self.observer.audit_event("planning.length_recovery")
                continue
            append_assistant_turn(messages, turn)
            if turn.text:
                last_text = turn.text
            if turn.finish_reason == "reasoning_cap":
                output_recoveries += 1
                if output_recoveries >= self.settings.max_consecutive_output_recoveries:
                    self.observer.audit_event(
                        "planning.output_recovery_limit",
                        reason=turn.finish_reason,
                        recoveries=output_recoveries,
                    )
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[Planning pause] This turn spent too long on hidden reasoning. "
                            "Keep the reasoning intensity unchanged, stop deliberating, and use "
                            "the next useful tool from the saved evidence. Do not reread files "
                            "or re-derive the whole design."
                        ),
                    }
                )
                self.observer.audit_event("planning.reasoning_cap_recovery")
                continue
            if not turn.tool_calls:
                break
            output_recoveries = 0
            has_inspection = any(
                call.name in _PLANNING_INSPECTION_TOOLS for call in turn.tool_calls
            )
            executable: list = []
            deferred_state: list = []
            overflow: list = []
            state_seen = False
            for call in turn.tool_calls:
                if call.name == "update_task_state" and (has_inspection or state_seen):
                    deferred_state.append(call)
                    continue
                if call.name == "update_task_state":
                    state_seen = True
                if len(executable) < MAX_TOOL_CALLS_PER_TURN:
                    executable.append(call)
                else:
                    overflow.append(call)
            results = await execute_tool_calls(
                executable, self.executor, self.context, self.registry
            )
            any_read = False
            for call, result in zip(executable, results, strict=True):
                if call.name == "update_task_state" and result.ok:
                    normalized = result.metadata.get("normalized", {})
                    if prompt_name == "contract":
                        contract_write = bool(result.metadata.get("contract_updated"))
                        requirement_write = (
                            normalized.get("requirements", {}).get("accepted", 0) > 0
                        )
                        wrote_state = wrote_state or contract_write or requirement_write
                    elif prompt_name == "planning":
                        plan_write = normalized.get("plan", {}).get("accepted", 0) > 0
                        wrote_state = wrote_state or plan_write
                any_read = any_read or call.name in (
                    "read_file",
                    "survey_repository",
                    "search_workspace",
                    "view_image",
                )
            append_tool_results_batch(messages, results)
            if any_read:
                read_rounds += 1
                if (
                    not wrote_state
                    and read_rounds >= self.settings.planning_read_rounds_before_force
                ):
                    self.observer.audit_event(
                        "planning.read_round_without_state",
                        prompt=prompt_name,
                        read_rounds=read_rounds,
                    )
            if wrote_state:
                self.observer.audit_event(
                    "planning.state_written",
                    prompt=prompt_name,
                    elapsed_sec=asyncio.get_running_loop().time() - self._phase_started_at,
                    read_rounds=read_rounds,
                    transport_timeouts=self._phase_transport_timeouts,
                )
            if deferred_state:
                reason = (
                    "Inspection results must be reviewed before update_task_state; "
                    "write state in the next model turn"
                    if has_inspection
                    else "At most one update_task_state call per turn"
                )
                append_skipped_tool_results(messages, deferred_state, reason)
            if len(turn.tool_calls) > len(executable) + len(deferred_state):
                append_skipped_tool_results(
                    messages,
                    overflow,
                    f"At most {MAX_TOOL_CALLS_PER_TURN} tool calls/turn; batch your calls",
                )
            if wrote_state:
                break
            if any_read:
                # Inspection without persisting leaves the next phase blind;
                # nudge once per idle round to write state before the phase ends.
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "You inspected evidence but have not called update_task_state yet. "
                            "Persist what you just extracted (requirements/contract for the "
                            "contract phase; plan milestones for the planning phase) via "
                            "update_task_state before proceeding."
                        ),
                    }
                )
        return last_text, messages

    async def build_contract(self) -> None:
        repository = {
            "entries": len(self.state.repository),
            "version_candidates": [
                entry.path for entry in self.state.repository.values() if entry.version_signals
            ],
            "types": sorted({entry.kind for entry in self.state.repository.values()}),
        }
        self._phase_transport_timeouts = 0
        self._phase_started_at = asyncio.get_running_loop().time()
        phase_deadline = self._phase_started_at + self.settings.planning_phase_timeout_sec
        _, messages = await self._run(
            "contract",
            f"Original task:\n{self.state.instruction}\n\n"
            f"Repository clues:\n{repository}\n\n"
            f"Current task state:\n{self.state.prompt_summary()}",
            phase_deadline=phase_deadline,
        )
        for _ in range(2):
            if any(
                requirement.title != "Original task objective"
                for requirement in self.state.requirements.values()
            ):
                break
            _, messages = await self._run(
                "contract",
                "Reminder: no actual requirements have been registered via update_task_state yet. "
                "Call update_task_state now with typed operations: set_contract plus up "
                "to 8 upsert_requirement operations. Each requirement needs only statement, "
                "source, optional acceptance, and optional hard. Inspect the previous tool "
                "result before rereading evidence.",
                messages=messages,
                phase_deadline=phase_deadline,
            )
        self._retain_turns(messages)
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
        self._phase_transport_timeouts = 0
        self._phase_started_at = asyncio.get_running_loop().time()
        phase_deadline = self._phase_started_at + self.settings.planning_phase_timeout_sec
        _, messages = await self._run(
            "planning",
            (
                f"Original task:\n{self.state.instruction}\n\n"
                f"Current task state:\n{self.state.prompt_summary()}"
            ),
            phase_deadline=phase_deadline,
            history=self.state.archive,
        )
        for _ in range(2):
            fallback_only = (
                not self.state.plan
                or self.state.plan[0].title == "Analyze inputs and produce deliverables"
            )
            if not fallback_only:
                break
            _, messages = await self._run(
                "planning",
                "Reminder: no real plan milestones have been registered via update_task_state yet. "
                "Call update_task_state with a flat operations array containing "
                "upsert_plan operations. Each milestone needs only title, verification, "
                "and optional id/status. Inspect the previous tool result before rereading "
                "evidence.",
                messages=messages,
                phase_deadline=phase_deadline,
                history=self.state.archive,
            )
        self._retain_turns(messages)
        if not self.state.plan:
            self.state.plan.append(
                PlanStep(
                    id="s1",
                    title="Analyze inputs and produce deliverables",
                    verification="Verify deliverables, units, constraints, standards",
                )
            )
        for index, step in enumerate(self.state.plan[:24]):
            if not step.verification:
                step.verification = "Check output files and key conclusions"
            if index == 0 and step.status == "pending":
                step.status = "running"
        if len(self.state.plan) > 24:
            self.state.plan = self.state.plan[:24]
