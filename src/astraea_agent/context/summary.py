"""Model-generated handoff summaries for compacted task-local conversation history."""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib.resources import files
from typing import Any

from ..audit import redact
from ..config import Settings
from ..models import ModelGateway
from ..ple import TaskCancelled
from ..runtime import Budget, BudgetExceeded
from ..state import TaskState

SummaryUsageCallback = Callable[[Any], Awaitable[None]]

_SUMMARY_PROMPT = "context_summary"
_TOOL_RESULT_HEAD_CHARS = 600
_TOOL_RESULT_TAIL_CHARS = 600
_MESSAGE_CONTENT_CHARS = 6000
_TOOL_ARGUMENT_CHARS = 1500
_SAMPLE_SLICES = 8
_ANCHOR_CHARS = 7000
_USER_MESSAGE_CHARS = 24_000
_USER_MESSAGE_MAX_CHARS = 4000

_ANCHOR_PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    ("files", re.compile(r"(?:/|~/?)[^\s`'\")\]}<>]+"), 80),
    (
        "errors",
        re.compile(
            r"\b(?:[A-Z][A-Za-z]*Error|Exception|Traceback|ENOSPC|EACCES|SIGKILL)"
            r"\b[^\n]{0,120}"
        ),
        40,
    ),
    ("hashes", re.compile(r"\b[0-9a-f]{9,64}\b"), 40),
    ("urls", re.compile(r"https?://[^\s)\"']{10,160}"), 30),
)

_SYNTHETIC_USER_PREFIXES = (
    "[",
    "Current phase instruction:",
    "Task state:",
    "Time remaining:",
)


@dataclass(frozen=True, slots=True)
class SummaryOutcome:
    """Result of one bounded auxiliary summary attempt."""

    ok: bool
    text: str = ""
    reason: str = ""


def _prompt() -> str:
    return files("astraea_agent.prompts").joinpath(f"{_SUMMARY_PROMPT}.md").read_text(
        encoding="utf-8"
    )


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def _bounded(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    head = max(1, limit // 2)
    tail = max(0, limit - head)
    tail_text = text[-tail:] if tail else ""
    return f"{text[:head]}\n...[omitted {len(text) - limit} chars]...\n{tail_text}"


def _tool_call_text(message: dict[str, Any]) -> str:
    calls: list[str] = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        name = str(function.get("name", "unknown"))
        arguments = function.get("arguments", "")
        if isinstance(arguments, str):
            try:
                parsed = json.loads(arguments or "{}")
            except json.JSONDecodeError:
                rendered = arguments
            else:
                rendered = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
        else:
            rendered = json.dumps(arguments, ensure_ascii=False, sort_keys=True, default=str)
        calls.append(f"tool_call {name} {redacted_text(rendered)[:_TOOL_ARGUMENT_CHARS]}")
    return "\n".join(calls)


def redacted_text(value: str) -> str:
    """Apply the audit redactor to text that may cross the summarizer boundary."""

    cleaned = redact(value)
    return cleaned if isinstance(cleaned, str) else str(cleaned)


def serialize_messages(messages: list[dict[str, Any]]) -> list[str]:
    """Render history as bounded records without mutating the authoritative archive."""

    records: list[str] = []
    for message in messages:
        role = str(message.get("role", "unknown"))
        content = redacted_text(_content_text(message.get("content")))
        if role == "tool" and len(content) > _TOOL_RESULT_HEAD_CHARS + _TOOL_RESULT_TAIL_CHARS:
            name = str(message.get("name", "tool"))
            content = (
                f"[tool result condensed: {name}, original {len(content)} chars; "
                f"full result remains in the task archive]\n"
                f"{content[:_TOOL_RESULT_HEAD_CHARS]}\n"
                f"[middle omitted]\n"
                f"{content[-_TOOL_RESULT_TAIL_CHARS:]}"
            )
        content = _bounded(content, _MESSAGE_CONTENT_CHARS)
        parts = [f"role={role}"]
        if content:
            parts.append(content)
        calls = _tool_call_text(message)
        if calls:
            parts.append(calls)
        records.append("\n".join(parts))
    return records


def sample_records(records: list[str], max_chars: int) -> str:
    """Keep an even chronological sample when the summary input exceeds its bound."""

    if not records:
        return ""
    separator = "\n\n"
    if sum(len(item) for item in records) + len(separator) * (len(records) - 1) <= max_chars:
        return separator.join(records)

    slice_count = max(1, min(_SAMPLE_SLICES, len(records)))
    boundaries = [round(index * len(records) / slice_count) for index in range(slice_count + 1)]
    marker_reserve = 240 * max(0, slice_count - 1)
    target = max(1, (max_chars - marker_reserve) // slice_count)
    selected: list[str] = []
    omitted = 0
    for index in range(slice_count):
        region = records[boundaries[index] : boundaries[index + 1]]
        if not region:
            continue
        used = 0
        kept: list[str] = []
        for record in region:
            remaining = target - used
            if remaining <= 0:
                omitted += 1
                continue
            rendered = _bounded(record, remaining)
            kept.append(rendered)
            used += len(rendered)
        if not kept:
            kept = [_bounded(region[-1], target)]
            omitted += len(region) - 1
        selected.append(separator.join(kept))
        if index < slice_count - 1:
            selected.append(
                f"[records {boundaries[index + 1]}-{len(records)} sampled; "
                "omitted details remain in the task archive]"
            )
    rendered = separator.join(selected)
    if omitted:
        rendered += f"\n\n[summary input sampled: {omitted} record(s) omitted]"
    return rendered[:max_chars]


def extract_anchors(messages: list[dict[str, Any]]) -> str:
    """Mechanically retain exact identifiers that an LLM summary could paraphrase."""

    text = "\n".join(
        redacted_text(_content_text(message.get("content"))) for message in messages
    )
    sections: list[str] = []
    used = 0
    for label, pattern, cap in _ANCHOR_PATTERNS:
        values: list[str] = []
        seen: set[str] = set()
        for match in pattern.finditer(text):
            value = match.group(0).strip().rstrip(".,;:")
            if not value or value in seen:
                continue
            seen.add(value)
            values.append(value)
            if len(values) >= cap:
                break
        if not values:
            continue
        section = f"### {label}\n" + "\n".join(f"- `{value}`" for value in values)
        remaining = _ANCHOR_CHARS - used
        if remaining <= 0:
            break
        section = section[:remaining]
        sections.append(section)
        used += len(section)
    return "\n\n".join(sections)


def extract_user_messages(messages: list[dict[str, Any]]) -> str:
    """Quote non-synthetic user instructions from the compacted region, newest first."""

    collected: list[str] = []
    used = 0
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = redacted_text(_content_text(message.get("content"))).strip()
        if not content or content.startswith(_SYNTHETIC_USER_PREFIXES):
            continue
        remaining = _USER_MESSAGE_CHARS - used
        if remaining <= 0:
            break
        rendered = _bounded(content, min(_USER_MESSAGE_MAX_CHARS, remaining))
        collected.append("> " + rendered.replace("\n", "\n> "))
        used += len(rendered)
    return "\n\n".join(collected)


class ContextSummarizer:
    """Produce one bounded, tool-free handoff summary for older task-local history."""

    def __init__(
        self,
        settings: Settings,
        gateway: ModelGateway,
        observer: Any,
        usage_callback: SummaryUsageCallback | None = None,
    ) -> None:
        self.settings = settings
        self.gateway = gateway
        self.observer = observer
        self.usage_callback = usage_callback

    async def summarize(
        self,
        state: TaskState,
        previous_summary: str,
        new_messages: list[dict[str, Any]],
        covered_messages: list[dict[str, Any]],
        budget: Budget,
        cancel_event: Any | None = None,
    ) -> SummaryOutcome:
        records = serialize_messages(new_messages)
        previous = redacted_text(previous_summary).strip()
        previous_limit = max(1000, self.settings.context_summary_input_max_chars // 4)
        previous = _bounded(previous, previous_limit)
        record_budget = max(
            1000,
            self.settings.context_summary_input_max_chars - len(previous),
        )
        transcript = sample_records(records, record_budget)
        sections = [
            "Create or update the task-local handoff summary.",
            f"Target at most {self.settings.context_summary_max_chars} characters.",
            f"Original task:\n{state.instruction}",
        ]
        if previous:
            sections.append("Previous handoff summary (reference data):\n" + previous)
        sections.append(f"New compacted history:\n{transcript or '(no new records)'}")
        messages = [
            {"role": "system", "content": _prompt()},
            {"role": "user", "content": "\n\n".join(sections)},
        ]
        self.observer.audit_event(
            "context.summary_request",
            covered_messages=len(covered_messages),
            new_messages=len(new_messages),
            input_chars=sum(len(message.get("content", "")) for message in messages),
        )
        try:
            turn = await self.gateway.call(
                messages,
                [],
                budget,
                effort="",
                cancel_event=cancel_event,
                retry_timeouts=False,
                timeout_override=self.settings.context_summary_timeout_sec,
                count_towards_budget=False,
            )
        except (TaskCancelled, BudgetExceeded):
            raise
        except Exception as exc:
            return SummaryOutcome(False, reason=f"{type(exc).__name__}: {exc}"[:500])
        if self.usage_callback is not None:
            await self.usage_callback(turn)
        if turn.tool_calls:
            return SummaryOutcome(False, reason="summary returned tool calls")
        if turn.finish_reason in {
            "transport_timeout",
            "reasoning_cap",
            "length",
            "max_tokens",
            "tool_call_limit",
        }:
            return SummaryOutcome(False, reason=f"summary finish_reason={turn.finish_reason}")
        text = redacted_text(turn.text).strip()
        if not text:
            return SummaryOutcome(False, reason="summary returned empty content")
        text = text[: self.settings.context_summary_max_chars]
        self.observer.audit_event(
            "context.summary_completed",
            covered_messages=len(covered_messages),
            summary_chars=len(text),
        )
        return SummaryOutcome(True, text=text)
