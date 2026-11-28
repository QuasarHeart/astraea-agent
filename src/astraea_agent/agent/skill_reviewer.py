"""Independent, tool-free reviewer for task-local interaction-derived skills."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

from ..audit import redact
from ..config import Settings
from ..context import ContextBuilder, load_prompt
from ..contracts import ModelTurn
from ..models import ModelGateway
from ..observability import Observer, SecretRedactor
from ..ple import TaskCancelled
from ..runtime import Budget, BudgetExceeded
from ..state import TaskState
from ..state.task_skills import TaskSkillStore
from ..structured import (
    SKILL_REVIEW_SCHEMA,
    StructuredOutputError,
    extract_json,
    validate_structured,
)

UsageCallback = Callable[[ModelTurn], Awaitable[None]]


def _sanitize_transcript(archive: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sanitized = redact(copy.deepcopy(archive))
    for message in sanitized:
        content = message.get("content")
        if isinstance(content, list):
            safe_parts = []
            for part in content:
                if not isinstance(part, dict) or part.get("type") != "text":
                    continue
                safe_parts.append(
                    {
                        "type": "text",
                        "text": _redact_unstructured_secrets(str(part.get("text", ""))),
                    }
                )
            message["content"] = safe_parts
        elif isinstance(content, str):
            message["content"] = _redact_unstructured_secrets(content)
        calls = message.get("tool_calls") or []
        for call in calls:
            function = call.get("function") or {}
            name = str(function.get("name", ""))
            if name in {"write_file", "edit_file"}:
                function["arguments"] = "[write payload omitted from skill review]"
            elif isinstance(function.get("arguments"), str):
                arguments = function["arguments"]
                try:
                    parsed = json.loads(arguments)
                except json.JSONDecodeError:
                    function["arguments"] = _redact_unstructured_secrets(arguments)
                else:
                    function["arguments"] = json.dumps(
                        _redact_structured_secrets(parsed), ensure_ascii=False
                    )
    return sanitized


def _flatten_for_review(archive: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Re-render a transcript as plain text for a tool-free request.

    Sending tool_calls/tool-result messages without declaring tools makes
    OpenAI-compatible servers reject the request (BadRequestError), and the
    reviewer could still be tempted to emit tool calls. Flattening keeps the
    evidence (names, arguments, error text) while making the request a pure
    text conversation.
    """
    flattened: list[dict[str, Any]] = []
    for message in archive:
        role = str(message.get("role", "user"))
        text_parts: list[str] = []
        content = message.get("content")
        if isinstance(content, str):
            text_parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    text_parts.append(str(part.get("text", "")))
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            text_parts.append(
                f"tool_call: {function.get('name', '')} {str(function.get('arguments', ''))[:2000]}"
            )
        text = "\n".join(part for part in text_parts if part)
        if role == "tool":
            flattened.append({"role": "user", "content": f"tool result:\n{text[:4000]}"})
        elif text:
            flattened.append(
                {
                    "role": role if role in {"system", "user", "assistant"} else "user",
                    "content": text[:6000],
                }
            )
    return flattened


def _redact_structured_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return SecretRedactor.clean(
            {str(key): _redact_structured_secrets(item) for key, item in value.items()}
        )
    if isinstance(value, list):
        return [_redact_structured_secrets(item) for item in value]
    if isinstance(value, str):
        return _redact_unstructured_secrets(value)
    return value


def _redact_unstructured_secrets(value: str) -> str:
    patterns = (
        r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*",
        r"\bsk-[A-Za-z0-9_-]{8,}",
        r"\bAIza[0-9A-Za-z_-]{20,}",
        r"\bgh[pousr]_[A-Za-z0-9]{20,}",
        r"(?i)\b(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|passwd|"
        r"secret|authorization)\b\s*[:=]\s*[\"']?[^\s,;\"']+",
        r"(?i)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
        r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
    )
    for pattern in patterns:
        value = re.sub(pattern, "[REDACTED]", value, flags=re.DOTALL)
    return value


class TaskSkillReviewer:
    def __init__(
        self,
        state: TaskState,
        gateway: ModelGateway,
        settings: Settings,
        observer: Observer,
        budget: Budget,
        usage_callback: UsageCallback,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.state = state
        self.gateway = gateway
        self.settings = settings
        self.observer = observer
        self.budget = budget
        self.usage_callback = usage_callback
        self.cancel_event = cancel_event
        self.context_builder = ContextBuilder(settings, gateway.profile)

    async def review(self, archive_copy: list[dict[str, Any]], store: TaskSkillStore) -> int:
        """Review a detached transcript copy; never mutate the main archive or execute tools."""
        state_copy = copy.deepcopy(self.state)
        sanitized_copy = _sanitize_transcript(archive_copy)
        transcript = _flatten_for_review(sanitized_copy)
        messages = [
            {"role": "system", "content": self.context_builder.system_prompt([])},
            *transcript,
            {"role": "user", "content": load_prompt("skill_review")},
        ]
        messages = self.context_builder.compact(state_copy, messages, tools=[])
        self.budget.ensure_soft_active()
        soft_remaining = self.budget.soft_remaining_sec
        review_timeout = (
            float(self.settings.skill_review_timeout_sec)
            if soft_remaining is None
            else min(float(self.settings.skill_review_timeout_sec), soft_remaining - 5.0)
        )
        if review_timeout <= 0:
            self.observer.audit_event("skill_review.skipped", reason="insufficient_time")
            return 0
        deadline = asyncio.get_running_loop().time() + review_timeout
        response_format = {
            "type": "json_schema",
            "json_schema": {
                "name": "skill_review",
                "strict": True,
                "schema": SKILL_REVIEW_SCHEMA,
            },
        }
        for attempt in range(self.settings.max_structured_repairs + 1):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                self.observer.audit_event("skill_review.skipped", reason="review_timeout")
                return 0
            try:
                turn = await asyncio.wait_for(
                    self.gateway.call(
                        messages,
                        [],
                        self.budget,
                        effort=None,
                        cancel_event=self.cancel_event,
                        response_format=response_format,
                    ),
                    timeout=remaining,
                )
            except TaskCancelled:
                raise
            except BudgetExceeded:
                self.observer.audit_event("skill_review.skipped", reason="budget_exhausted")
                return 0
            except TimeoutError:
                self.observer.audit_event("skill_review.skipped", reason="review_timeout")
                return 0
            except Exception as exc:
                self.observer.audit_event(
                    "skill_review.failed", error=f"{type(exc).__name__}: {exc}"
                )
                return 0
            self.context_builder.note_usage(turn.usage.input_tokens)
            await self.usage_callback(turn)
            if turn.tool_calls:
                self.observer.audit_event("skill_review.rejected", reason="unexpected_tool_calls")
                return 0
            try:
                response = extract_json(turn.text)
                validate_structured(response, SKILL_REVIEW_SCHEMA)
            except StructuredOutputError as exc:
                self.observer.audit_event(
                    "skill_review.repair",
                    attempt=attempt + 1,
                    category=exc.category,
                    path=exc.path,
                    error=str(exc),
                )
                if attempt >= self.settings.max_structured_repairs:
                    self.observer.audit_event(
                        "skill_review.rejected",
                        reason=exc.category,
                        path=exc.path,
                        error=str(exc),
                    )
                    return 0
                messages.append({"role": "assistant", "content": turn.text})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"Previous response failed structured validation: {exc.category} "
                            f"at {exc.path or '<root>'}: {exc}. Return only corrected JSON "
                            "matching the required skill_review schema; no prose or Markdown."
                        ),
                    }
                )
                continue
            skills = response["skills"]
            try:
                added = store.add_skills(skills)
            except OSError as exc:
                self.observer.audit_event(
                    "skill_review.store_failed", error=f"{type(exc).__name__}: {exc}"
                )
                return 0
            self.observer.audit_event("skill_review.completed", added=added, repairs=attempt)
            return added
        return 0
