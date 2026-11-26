"""Independent execution-armed verification stage."""

from __future__ import annotations

import asyncio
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
    append_tool_results_batch,
    execute_tool_calls,
)

# PLE tasks are in English; the verifier answers in English.
# Accept both English and legacy Chinese verdict lines, plus Markdown
# wrappers (bold, headings) and a trailing JSON verdict block.
_MARKDOWN_CHARS = r"\*`#_~"

_VERDICT_RE = re.compile(
    r"^\s*[" + _MARKDOWN_CHARS + r"]*\s*(?:Verdict|Conclusion)\s*[:：]\s*[*`#]*\s*"
    r"(PASS|FAIL|NEEDS_REPAIR|NEEDS REPAIR|APPROVED|REJECTED)"
    r"\s*[*`#]*\s*$",
    re.MULTILINE | re.IGNORECASE,
)

_JSON_VERDICT_RE = re.compile(
    r'"verdict"\s*:\s*"(PASS|NEEDS_REPAIR|FAIL|APPROVED|REJECTED)"', re.IGNORECASE
)


def _normalize_verdict_token(raw: str) -> bool:
    token = raw.strip().upper().replace("NEEDS REPAIR", "NEEDS_REPAIR")
    if token in {"PASS", "APPROVED"}:
        return False
    return True


def parse_verdict(report: str) -> bool | None:
    """Parse the verdict line; True = needs repair, None = no verdict."""
    # Prefer an explicit JSON verdict block when present (most structured).
    json_matches = _JSON_VERDICT_RE.findall(report)
    if json_matches:
        return _normalize_verdict_token(json_matches[-1])
    matches = _VERDICT_RE.findall(report)
    if not matches:
        return None
    # findall returns a tuple of groups; take the last non-empty capture.
    last_raw = matches[-1]
    last = next(
        (item for item in (last_raw if isinstance(last_raw, tuple) else (last_raw,)) if item), ""
    )
    if not last:
        return None
    return _normalize_verdict_token(str(last))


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
        self.context = replace(
            context,
            state=copy.deepcopy(state),
            mcp_read_only_only=True,
            mcp_exposed_tools=[],
            mcp_pending_tools=None,
            task_skills=None,
            read_semaphore=asyncio.Semaphore(max(1, settings.max_read_concurrency)),
        )
        self.settings = settings
        self.observer = observer
        self.usage_callback = usage_callback
        self.registry = ToolRegistry()
        for name in (
            "inspect_workspace",
            "read_file",
            "search_workspace",
            "view_image",
            "run_command",
            "mcp_search",
            "mcp_describe",
        ):
            try:
                tool = full_registry.get(name)
            except ValueError:
                continue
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
        for round_index in range(11):
            tools = self.registry.schemas() if round_index < 10 else []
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
            except TaskCancelled:
                raise
            except Exception as exc:
                self.observer.emit("verification.failed", error=type(exc).__name__)
                return f"Verification incomplete: {type(exc).__name__}"
            self.context_builder.note_usage(turn.usage.input_tokens)
            if self.usage_callback is not None:
                await self.usage_callback(turn)
            if turn.finish_reason in {"length", "max_tokens"}:
                if turn.text:
                    messages.append({"role": "assistant", "content": turn.text})
                report = turn.text or "Verification response truncated by output-token limit"
                break
            append_assistant_turn(messages, turn)
            if not turn.tool_calls:
                report = turn.text
                break
            if round_index == 10:
                report = turn.text
                break
            executable = turn.tool_calls[:MAX_TOOL_CALLS_PER_TURN]
            results = await execute_tool_calls(
                executable, self.executor, self.context, self.registry
            )
            append_tool_results_batch(messages, results)
            if len(turn.tool_calls) > len(executable):
                append_skipped_tool_results(
                    messages,
                    turn.tool_calls[len(executable) :],
                    f"At most {MAX_TOOL_CALLS_PER_TURN} tool calls/turn; batch your calls",
                )
        return report or "Verification produced no verdict"
