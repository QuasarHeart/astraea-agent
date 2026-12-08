"""Independent execution-armed verification stage."""

from __future__ import annotations

import asyncio
import copy
import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from ..config import Settings
from ..context import ContextBuilder, load_prompt
from ..contracts import ModelTurn
from ..models import ModelGateway
from ..observability import Observer
from ..ple import TaskCancelled
from ..runtime import BudgetExceeded
from ..state import TaskState
from ..structured import (
    VERIFIER_SCHEMA,
    StructuredOutputError,
    extract_json_values,
    validate_structured,
)
from ..tools import ToolContext, ToolDefinition, ToolExecutor, ToolRegistry
from ..tools.verification import VERIFIER_COMMAND_SCHEMA, run_verifier_command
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
    """Parse a structured verdict, then fall back to legacy text markers."""
    candidates = extract_json_values(report)
    for payload in reversed(candidates):
        if not isinstance(payload, dict) or not isinstance(payload.get("verdict"), str):
            continue
        try:
            validate_structured(payload, VERIFIER_SCHEMA)
        except StructuredOutputError:
            continue
        return _normalize_verdict_token(payload["verdict"])
    if candidates:
        return None
    # Legacy fallback for reports that only contain a verdict fragment.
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
        names = ["read_file", "search_workspace", "view_image"]
        if context.mcp.has_tools:
            names.extend(["mcp_search", "mcp_describe"])
        for name in names:
            try:
                tool = full_registry.get(name)
            except ValueError:
                continue
            self.registry.register(
                ToolDefinition(tool.name, tool.description, tool.schema, tool.handler, tool.mode)
            )
        self.registry.register(
            ToolDefinition(
                "run_verifier_command",
                "Run a bounded read-only verification command for parsers, schema checks, "
                "and independent recomputation. Do not modify files.",
                VERIFIER_COMMAND_SCHEMA,
                run_verifier_command,
                "read",
            )
        )
        self.executor = ToolExecutor(self.registry, settings, observer)
        self.prompt = load_prompt("verification")
        self.context_builder = ContextBuilder(
            settings,
            gateway.profile,
            summary_gateway=gateway,
            summary_usage_callback=usage_callback,
            summary_observer=observer,
        )
        self.completed = False

    async def run(self, issues: list[ValidationIssue]) -> str:
        self.completed = False
        if not self.settings.verification_enabled:
            self.completed = True
            return "Verification disabled"
        self.context.budget.ensure_soft_active()
        messages = [
            {
                "role": "system",
                "content": self.context_builder.system_prompt(self.registry.schemas()),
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
        output_recoveries = 0
        transport_timeouts = 0
        force_verdict = False
        for round_index in range(11):
            tools = self.registry.schemas() if round_index < 10 else []
            messages[0]["content"] = self.context_builder.system_prompt(tools)
            try:
                await self.context_builder.prepare(
                    self.context.state,
                    self.context.budget,
                    messages,
                    tools=tools,
                    cancel_event=self.context.transport.cancelled,
                )
                messages = self.context_builder.compact(self.context.state, messages, tools=tools)
                turn = await self.gateway.call(
                    messages,
                    tools,
                    self.context.budget,
                    effort=self.settings.effort_for_phase("verify"),
                    cancel_event=self.context.transport.cancelled,
                    tool_choice="none" if force_verdict else None,
                    retry_timeouts=False,
                    response_format=(
                        {
                            "type": "json_schema",
                            "json_schema": {
                                "name": "verification_verdict",
                                "strict": True,
                                "schema": VERIFIER_SCHEMA,
                            },
                        }
                        if not tools
                        else None
                    ),
                )
            except BudgetExceeded:
                break
            except TaskCancelled:
                raise
            except Exception as exc:
                self.observer.emit("verification.failed", error=type(exc).__name__)
                return f"Verification incomplete: {type(exc).__name__}"
            self.context_builder.note_usage(turn.usage.input_tokens)
            if turn.finish_reason == "transport_timeout":
                transport_timeouts += 1
                self.observer.audit_event(
                    "verification.transport_timeout",
                    timeouts=transport_timeouts,
                )
                if transport_timeouts >= self.settings.max_transport_timeouts:
                    report = "Verification incomplete: repeated model transport timeouts"
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[Verification timeout] The previous request stalled. Keep the "
                            "configured reasoning intensity unchanged. Return the concise "
                            "verdict JSON now from the evidence already available. Do not start "
                            "another broad investigation."
                        ),
                    }
                )
                force_verdict = True
                continue
            if self.usage_callback is not None:
                await self.usage_callback(turn)
            if turn.finish_reason in {"reasoning_cap", "length", "max_tokens", "tool_call_limit"}:
                output_recoveries += 1
                if turn.text:
                    messages.append({"role": "assistant", "content": turn.text})
                if output_recoveries >= self.settings.max_consecutive_output_recoveries:
                    report = (
                        "Verification incomplete: consecutive reasoning/output limits reached"
                    )
                    self.observer.audit_event(
                        "verification.output_recovery_limit",
                        reason=turn.finish_reason,
                        recoveries=output_recoveries,
                    )
                    break
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "[Verification pause] Keep the configured reasoning intensity "
                            "unchanged. Stop deliberating and return a concise verdict now: "
                            "PASS, FAIL, or NEEDS_REPAIR, followed only by decisive findings. "
                            "Do not start another broad investigation."
                        ),
                    }
                )
                self.observer.audit_event(
                    "verification.output_recovery",
                    reason=turn.finish_reason,
                    recoveries=output_recoveries,
                )
                force_verdict = True
                continue
            append_assistant_turn(messages, turn)
            if not turn.tool_calls:
                report = turn.text
                if parse_verdict(report) is None:
                    report = await self._repair_verdict(messages, report)
                self.completed = True
                break
            output_recoveries = 0
            force_verdict = False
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

    async def _repair_verdict(self, messages: list[dict[str, Any]], report: str) -> str:
        repair_messages = copy.deepcopy(messages)
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "verification_verdict",
                "strict": True,
                "schema": VERIFIER_SCHEMA,
            },
        }
        latest = report
        for attempt in range(self.settings.max_structured_repairs):
            repair_messages.append(
                {
                    "role": "user",
                    "content": (
                        "Previous verification response had no parseable verdict. Return only "
                        "JSON matching the required schema: verdict, summary, findings. "
                        "Do not emit tool-call XML, Markdown, or prose outside the JSON."
                    ),
                }
            )
            try:
                turn = await self.gateway.call(
                    repair_messages,
                    [],
                    self.context.budget,
                    effort=self.settings.effort_for_phase("verify"),
                    cancel_event=self.context.transport.cancelled,
                    response_format=response_format,
                )
            except TaskCancelled:
                raise
            except Exception as exc:
                self.observer.audit_event(
                    "verification.verdict_repair_failed",
                    attempt=attempt + 1,
                    error=f"{type(exc).__name__}: {exc}",
                )
                return latest
            self.context_builder.note_usage(turn.usage.input_tokens)
            if self.usage_callback is not None:
                await self.usage_callback(turn)
            if turn.tool_calls:
                return latest
            latest = turn.text
            if parse_verdict(latest) is not None:
                self.observer.audit_event("verification.verdict_repaired", attempt=attempt + 1)
                return latest
            repair_messages.append({"role": "assistant", "content": latest})
        return latest
