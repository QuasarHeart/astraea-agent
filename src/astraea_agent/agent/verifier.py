"""Independent read-only verification stage."""

from __future__ import annotations

import copy
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace

from ..config import Settings
from ..context import ContextBuilder, load_prompt
from ..contracts import ModelTurn
from ..models import ModelGateway
from ..observability import Observer
from ..ple import TaskCancelled
from ..runtime import BudgetExceeded
from ..state import TaskState
from ..tools import ToolContext, ToolDefinition, ToolExecutor, ToolRegistry
from ..verification import ValidationIssue, format_issues
from .loop_helpers import (
    MAX_TOOL_CALLS_PER_TURN,
    append_assistant_turn,
    append_skipped_tool_results,
    append_tool_result,
    execute_tool_calls,
)

# PLE tasks are in English; the verifier answers in English.
# Accept both English and legacy Chinese verdict lines.
_VERDICT_RE = re.compile(
    r"^\s*(?:Verdict\s*[:：]\s*(PASS|NEEDS_REPAIR)|"
    r"(?:Verdict|Conclusion)\s*[:：]\s*"
    r"(PASS|FAIL|NEEDS_REPAIR|NEEDS REPAIR|APPROVED|REJECTED))\s*$",
    re.MULTILINE | re.IGNORECASE,
)


def parse_verdict(report: str) -> bool | None:
    """Parse the verdict line; True = needs repair, None = no verdict."""
    matches = _VERDICT_RE.findall(report)
    if not matches:
        return None
    # findall returns tuples of two groups; exactly one group is non-empty
    last = next((item for item in matches[-1] if item), "")
    if last in {"PASS", "APPROVED", "PASS "}:
        return False
    return True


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
            return "Verification disabled"
        self.context.budget.ensure_soft_active()
        messages = [
            {
                "role": "system",
                "content": ContextBuilder(self.settings, self.gateway.profile).policy,
            },
            {
                "role": "user",
                "content": (
                    f"{self.prompt}\n\nClean verification input:\n"
                    f"{self.state.verification_summary()}\n\n"
                    f"Deterministic checks:\n{format_issues(issues)}"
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
            except TaskCancelled:
                raise
            except Exception as exc:
                self.observer.emit("verification.failed", error=type(exc).__name__)
                return f"Verification incomplete: {type(exc).__name__}"
            if self.usage_callback is not None:
                await self.usage_callback(turn)
            append_assistant_turn(messages, turn)
            if not turn.tool_calls:
                report = turn.text
                break
            executable = turn.tool_calls[:MAX_TOOL_CALLS_PER_TURN]
            results = await execute_tool_calls(
                executable, self.executor, self.context, self.registry
            )
            for result in results:
                append_tool_result(messages, result)
            if len(turn.tool_calls) > len(executable):
                append_skipped_tool_results(
                    messages,
                    turn.tool_calls[len(executable) :],
                    f"At most {MAX_TOOL_CALLS_PER_TURN} tool calls/turn; batch your calls",
                )
        return report or "Verification produced no verdict"
