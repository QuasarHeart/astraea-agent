"""OpenAI Chat Completions streaming gateway."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from contextlib import suppress
from typing import Any

import httpx
from openai import AsyncOpenAI

from ..audit import jsonable
from ..config import Settings
from ..contracts import ModelTurn, ModelUsage, ToolCall
from ..observability import Observer
from ..ple import TaskCancelled
from ..runtime import Budget, BudgetExceeded
from ..structured import strictify_tool_schema
from .profiles import ModelProfile


class ModelProtocolError(RuntimeError):
    """Model response cannot be converted to the internal contract."""

    def __init__(self, message: str, finish_reason: str | None = None) -> None:
        super().__init__(message)
        self.finish_reason = finish_reason


class IncompleteStream(RuntimeError):
    """Streaming response ended abnormally."""


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


_CLEANUP_GRACE_SEC = 0.5
_STREAM_CLOSE_GRACE_SEC = 1.0


def _consume_task_result(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    with suppress(Exception):
        task.exception()


async def _cancel_task_bounded(
    task: asyncio.Task[Any], grace: float = _CLEANUP_GRACE_SEC
) -> None:
    if task.done():
        _consume_task_result(task)
        return
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=grace)
    if task in done:
        _consume_task_result(task)
    else:
        task.add_done_callback(_consume_task_result)


async def _close_stream_bounded(stream: Any) -> None:
    close = _field(stream, "close")
    if close is None:
        return
    task = asyncio.create_task(close())
    done, _ = await asyncio.wait({task}, timeout=_STREAM_CLOSE_GRACE_SEC)
    if task in done:
        _consume_task_result(task)
    else:
        task.cancel()
        task.add_done_callback(_consume_task_result)


def _strip_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Replace multimodal blocks with a text placeholder (vision fallback)."""
    stripped = copy.deepcopy(messages)
    for message in stripped:
        content = message.get("content")
        if isinstance(content, list):
            parts: list[dict[str, Any]] = []
            for part in content:
                if isinstance(part, dict) and part.get("type") in {"image_url", "image"}:
                    parts.append(
                        {"type": "text", "text": "[image omitted: model rejected vision input]"}
                    )
                elif isinstance(part, dict) and part.get("type") == "input_image":
                    parts.append(
                        {"type": "text", "text": "[image omitted: model rejected vision input]"}
                    )
                else:
                    parts.append(part)
            message["content"] = parts
    return stripped


class ModelGateway:
    def __init__(
        self,
        settings: Settings,
        profile: ModelProfile,
        observer: Observer,
        client: Any | None = None,
    ) -> None:
        self.settings = settings
        self.profile = profile
        self.observer = observer
        self.model = os.environ.get("ASTRAEA_MODEL_NAME") or os.environ.get(
            "MODEL_NAME", "unknown-model"
        )
        self.client = client or AsyncOpenAI(
            base_url=os.environ.get("MODEL_BASE_URL") or os.environ.get("OPENAI_BASE_URL"),
            api_key=os.environ.get("MODEL_API_KEY") or os.environ.get("OPENAI_API_KEY"),
            max_retries=0,
            timeout=httpx.Timeout(
                connect=30.0,
                read=max(60.0, float(settings.stream_idle_timeout_sec) + 30.0),
                write=60.0,
                pool=60.0,
            ),
        )
        self._model_calls = 0
        self._no_reasoning_effort = False
        self._unsupported_tool_choices: set[str] = set()
        self._strict_tools_unsupported = False
        self._response_format_unsupported = False
        self._parallel_tool_calls_unsupported = False
        self._no_vision = False
        self._reasoning_passback_unsupported = False

    def _marked_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        marked = copy.deepcopy(messages)
        if not self.profile.reasoning_passback or self._reasoning_passback_unsupported:
            for message in marked:
                if message.get("role") != "assistant":
                    continue
                for key in ("reasoning_content", "reasoning", "thinking"):
                    message.pop(key, None)
        if not self.profile.explicit_cache:
            return marked
        # Stable-prefix breakpoints: system + frozen Turn-0 (+ last archive
        # entry before the dynamic tail). Never pin the volatile tail, which
        # carries budget/milestone text that changes every turn.
        indices: set[int] = {0}
        if len(marked) >= 2:
            indices.add(1)
        if len(marked) > 3:
            indices.add(len(marked) - 2)
        for index in indices:
            if index < 0 or index >= len(marked):
                continue
            content = marked[index].get("content")
            if isinstance(content, str) and content:
                marked[index]["content"] = [
                    {
                        "type": "text",
                        "text": content,
                        "cache_control": {"type": "ephemeral"},
                    }
                ]
        return marked

    # Retryable exception class names (exact match, no substring guessing).
    # Includes httpx streaming disconnects observed on hosted endpoints:
    # a peer that closes mid-chunked-body surfaces as RemoteProtocolError
    # (httpx) rather than the SDK's IncompleteStream, so it must retry.
    _RETRYABLE_NAMES = frozenset(
        {
            "APIConnectionError",
            "APITimeoutError",
            "RateLimitError",
            "InternalServerError",
            "TimeoutError",
            "ConnectionError",
            "ConnectError",
            "ReadTimeout",
            "ReadError",
            "WriteError",
            "PoolTimeout",
            "RemoteProtocolError",
            "IncompleteStream",
        }
    )

    @classmethod
    def _is_transient(cls, exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if status is not None:
            return status == 429 or 500 <= status <= 599
        if isinstance(exc, (TimeoutError, ConnectionError, OSError, IncompleteStream)):
            return True
        return type(exc).__name__ in cls._RETRYABLE_NAMES

    @staticmethod
    def _is_context_overflow(exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if status != 400:
            return False
        text = str(exc).lower()
        markers = (
            "context length",
            "context_length",
            "maximum context",
            "too long",
            "max_tokens",
            "prompt tokens",
            "input tokens",
            "exceeds",
            "overflow",
        )
        return any(marker in text for marker in markers)

    @staticmethod
    def _is_param_unsupported(exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if status != 400:
            return False
        text = str(exc).lower()
        markers = (
            "reasoning_effort",
            "reasoning",
            "image_url",
            "vision",
            "tool_choice",
            "parallel_tool_calls",
            "temperature",
            "top_p",
            "thinking",
            "cache_control",
            "strict",
            "response_format",
            "json_schema",
            "invalid schema",
            "additionalproperties",
            "required field",
        )
        return any(marker in text for marker in markers)

    @staticmethod
    def _is_reasoning_param_error(text: str) -> bool:
        if "reasoning_content" in text or "reasoning field" in text:
            return False
        markers = (
            "reasoning_effort",
            "reasoning.effort",
            "thinkingbudget",
            "thinking_budget",
            "thinkingconfig",
            "thinking config",
            "unsupported parameter: thinking",
            "unsupported parameter: reasoning",
            "thinking is not supported",
            "reasoning is not supported",
        )
        return any(marker in text for marker in markers)

    def _shrink_for_overflow(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        max_input_tokens: int | None = None,
    ) -> list[dict[str, Any]]:
        """Shrink request-local history while retaining task identity and valid groups."""
        from ..context.builder import (
            CHECKPOINT_PREFIX,
            _compact_message,
            _flatten,
            _history_groups,
            estimate_request_tokens,
        )

        shrunk = copy.deepcopy(messages)
        if len(shrunk) <= 1:
            return shrunk
        prefix: list[dict[str, Any]] = []
        first_user_index: int | None = None
        for index, message in enumerate(shrunk):
            if message.get("role") == "system":
                prefix.append(message)
            elif message.get("role") == "user":
                first_user_index = index
                break
            elif prefix:
                break
        if first_user_index is not None:
            prefix.append(shrunk[first_user_index])
        prefix_ids = {id(message) for message in prefix}
        last_user_index = next(
            (
                index
                for index in range(len(shrunk) - 1, -1, -1)
                if shrunk[index].get("role") == "user" and id(shrunk[index]) not in prefix_ids
            ),
            None,
        )
        tail = [shrunk[last_user_index]] if last_user_index is not None else []
        excluded_ids = prefix_ids | {id(message) for message in tail}
        middle = [message for message in shrunk if id(message) not in excluded_ids]
        groups = _history_groups(middle)
        for group in groups:
            for message in group:
                _compact_message(message, 200, 240)
        checkpoint = {
            "role": "user",
            "content": (
                f"{CHECKPOINT_PREFIX}\n"
                "This checkpoint is scoped only to the current task. Re-read task-local "
                "sources when needed. Older conversation detail was removed to recover "
                "from a context-window error."
            ),
        }
        recent = copy.deepcopy(groups[-self.settings.context_protect_recent_rounds :])
        result = [*prefix, checkpoint, *_flatten(recent), *tail]
        if max_input_tokens is None:
            return result

        def fits(candidate: list[dict[str, Any]]) -> bool:
            return estimate_request_tokens(candidate, tools) <= max_input_tokens

        if not fits(result):
            # Provider-proven overflow is the last emergency boundary. Demote
            # bulky bodies inside every protected round before surrendering the
            # oldest complete rounds.
            for group in recent:
                for message in group:
                    _compact_message(message, 80, 96, pressure=True)
            result = [*prefix, checkpoint, *_flatten(recent), *tail]
        while recent and not fits(result):
            recent.pop(0)
            result = [*prefix, checkpoint, *_flatten(recent), *tail]
        if not fits(result):
            raise RuntimeError(
                "Context overflow recovery cannot fit the immutable task prompt and tool schemas"
            )
        # Never truncate the original task brief or system policy as a retry
        # tactic. If those immutable inputs exceed this estimate, return the
        # smallest task-local projection and let the provider decide; a second
        # overflow then fails explicitly rather than changing task intent.
        return result

    async def call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        budget: Budget,
        effort: str | None = None,
        cancel_event: asyncio.Event | None = None,
        tool_choice: str | None = None,
        response_format: dict[str, Any] | None = None,
        retry_timeouts: bool = True,
        timeout_override: float | None = None,
        count_towards_budget: bool = True,
    ) -> ModelTurn:
        budget.ensure_active()
        if count_towards_budget:
            self._model_calls += 1
            if self._model_calls > self.settings.max_model_calls:
                raise BudgetExceeded("Model-call budget exhausted")

        requested_timeout: float = self.settings.model_call_timeout_sec
        if timeout_override is not None:
            requested_timeout = min(requested_timeout, max(0.1, float(timeout_override)))
        timeout = budget.clipped_timeout(requested_timeout, reserve=5)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        request_messages = messages
        context_recovery_attempts = 0
        for attempt in range(4):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise BudgetExceeded("Model-call total deadline reached")
            call_task = asyncio.create_task(
                self._call_once(
                    request_messages,
                    tools,
                    remaining,
                    effort or self.profile.default_effort,
                    tool_choice,
                    response_format,
                )
            )
            cancel_task = (
                asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
            )
            wait_set: set[asyncio.Task[Any]] = {call_task}
            if cancel_task is not None:
                wait_set.add(cancel_task)
            try:
                done, _ = await asyncio.wait(
                    wait_set,
                    timeout=remaining,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if not done:
                    self.observer.audit_event(
                        "model.call_timeout",
                        model=self.model,
                        attempt=attempt + 1,
                        timeout_sec=remaining,
                    )
                    raise TimeoutError("Model call deadline exceeded")
                if cancel_task is not None and cancel_task in done:
                    await _cancel_task_bounded(call_task)
                    raise TaskCancelled("Cancelled by evaluator")
                turn = await call_task
                if request_messages is not messages:
                    # Commit recovery only after a successful call, to this
                    # request's list (owned by the current task loop).
                    messages[:] = copy.deepcopy(request_messages)
                return turn
            except (TaskCancelled, BudgetExceeded):
                raise
            except Exception as exc:
                remaining = deadline - loop.time()
                if isinstance(exc, TimeoutError) and not retry_timeouts:
                    self.observer.audit_event(
                        "model.transport_timeout",
                        model=self.model,
                        attempt=attempt + 1,
                        error=str(exc),
                    )
                    return ModelTurn(finish_reason="transport_timeout")
                if (
                    self._is_context_overflow(exc)
                    and context_recovery_attempts < 2
                    and remaining > 0
                ):
                    # Context overflow: retry with a smaller task-local projection.
                    context_recovery_attempts += 1
                    self.observer.audit_event(
                        "model.context_recovery",
                        model=self.model,
                        attempt=context_recovery_attempts,
                        error=str(exc)[:500],
                    )
                    hard_input = min(
                        max(
                            1,
                            self.profile.max_context_tokens
                            - self.profile.effective_max_output_tokens,
                        ),
                        int(
                            self.profile.max_context_tokens * self.settings.context_emergency_ratio
                        ),
                    )
                    target_input = max(1, int(hard_input * (0.5**context_recovery_attempts)))
                    request_messages = self._shrink_for_overflow(
                        request_messages, tools, target_input
                    )
                    continue
                if self._is_param_unsupported(exc) and attempt < 3 and remaining > 0:
                    self.observer.audit_event(
                        "model.param_fallback",
                        model=self.model,
                        attempt=attempt + 1,
                        error=str(exc)[:800],
                    )
                    text = str(exc).lower()
                    handled = False
                    if (
                        self.settings.structured_output_mode == "auto"
                        and any(
                            marker in text
                            for marker in (
                                "strict",
                                "invalid schema",
                                "additionalproperties",
                                "required field",
                            )
                        )
                        and not self._strict_tools_unsupported
                    ):
                        self._strict_tools_unsupported = True
                        handled = True
                        self.observer.audit_event(
                            "model.strict_fallback", model=self.model, error=str(exc)[:800]
                        )
                    if (
                        self.settings.structured_output_mode == "auto"
                        and any(marker in text for marker in ("response_format", "json_schema"))
                        and not self._response_format_unsupported
                    ):
                        self._response_format_unsupported = True
                        handled = True
                        self.observer.audit_event(
                            "model.response_format_fallback",
                            model=self.model,
                            error=str(exc)[:800],
                        )
                    if self._is_reasoning_param_error(text):
                        self._no_reasoning_effort = True
                        handled = True
                    if (
                        self.profile.reasoning_passback
                        and not self._reasoning_passback_unsupported
                        and any(
                            marker in text
                            for marker in (
                                "reasoning_content",
                                "unknown field reasoning",
                                "reasoning field",
                            )
                        )
                    ):
                        self._reasoning_passback_unsupported = True
                        handled = True
                        self.observer.audit_event(
                            "model.reasoning_passback_fallback",
                            model=self.model,
                            error=str(exc)[:800],
                        )
                    if "tool_choice" in text and tool_choice:
                        self._unsupported_tool_choices.add(tool_choice)
                        handled = True
                    if "parallel_tool_calls" in text and not self._parallel_tool_calls_unsupported:
                        self._parallel_tool_calls_unsupported = True
                        handled = True
                        self.observer.audit_event(
                            "model.parallel_tool_calls_fallback",
                            model=self.model,
                            error=str(exc)[:800],
                        )
                    if any(marker in text for marker in ("image", "vision")):
                        self._no_vision = True
                        if request_messages is messages:
                            request_messages = _strip_images(messages)
                        else:
                            request_messages = _strip_images(request_messages)
                        handled = True
                    # Never silently drop the configured reasoning effort for
                    # an unrelated parameter error. Explicit reasoning-parameter
                    # incompatibility is the only effort fallback.
                    if not handled:
                        raise
                    continue
                if isinstance(exc, ModelProtocolError) and attempt < 2 and remaining > 0:
                    # Length-truncated tool JSON is not a format error to retry
                    # blindly; the loop's length hook handles it. Only retry
                    # genuine non-length protocol failures.
                    if getattr(exc, "finish_reason", None) in {"length", "max_tokens"}:
                        self.observer.audit_event(
                            "model.length_truncated",
                            model=self.model,
                            attempt=attempt + 1,
                            error=str(exc),
                        )
                        # Re-raise is not desired; _call_once already returns a
                        # turn for length. This branch is defensive.
                        raise
                    self.observer.audit_event(
                        "model.protocol_retry",
                        model=self.model,
                        attempt=attempt + 1,
                        error=str(exc),
                    )
                    request_messages = [
                        *request_messages,
                        {
                            "role": "user",
                            "content": (
                                f"Previous answer not parseable as tool calls ({exc})."
                                "Answer again: tool arguments must be a complete JSON object;"
                                "If the content is long, split it into multiple smaller tool calls."
                            ),
                        },
                    ]
                    continue
                # FIX: a single slow call must NOT be misread as global budget
                # exhaustion. `remaining` here is the *call* deadline, not the
                # 6h task budget. Retry transient failures while the global
                # budget still has time; BudgetExceeded is reserved for the
                # real task deadline (budget.ensure_active raises it).
                _global_left = budget.remaining_sec
                _global_ok = _global_left is None or _global_left > 120
                if attempt == 3 or not self._is_transient(exc):
                    self.observer.audit_event(
                        "model.error",
                        model=self.model,
                        attempt=attempt + 1,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                    if isinstance(exc, TimeoutError) and _global_ok:
                        # Single-call timeout with global time left:
                        # retry instead of killing the whole run.
                        self.observer.audit_event(
                            "model.timeout_retry",
                            model=self.model,
                            attempt=attempt + 1,
                        )
                        delay = min(2**attempt, 8, 10)
                        await asyncio.sleep(delay)
                        continue
                    if remaining <= 0 and self._is_transient(exc) and not _global_ok:
                        raise BudgetExceeded("Task budget exhausted") from exc
                    raise
                delay = max(1, min(2**attempt, 8, remaining))
                self.observer.emit(
                    "model.retry",
                    attempt=attempt + 1,
                    delay_sec=delay,
                    error=type(exc).__name__,
                )
                self.observer.audit_event(
                    "model.retry",
                    attempt=attempt + 1,
                    delay_sec=delay,
                    error_type=type(exc).__name__,
                    error=str(exc),
                )
                await asyncio.sleep(delay)
            finally:
                await _cancel_task_bounded(call_task)
                if cancel_task is not None and not cancel_task.done():
                    await _cancel_task_bounded(cancel_task)
        raise RuntimeError("Model retry logic did not complete")

    def _audit_response(self, turn: ModelTurn, reasoning_content: str) -> None:
        response = turn.model_dump()
        response["reasoning_content"] = reasoning_content
        self.observer.audit_event(
            "model.response",
            model=self.model,
            response=response,
        )

    def _reasoning_cap_turn(
        self,
        usage: ModelUsage,
        reasoning_chars: int,
        trigger: str,
        text: str = "",
        reasoning_content: str = "",
    ) -> ModelTurn:
        self.observer.audit_event(
            "model.reasoning_cap",
            model=self.model,
            reasoning_chars=reasoning_chars,
            reasoning_cap=self.settings.reasoning_char_cap,
            trigger=trigger,
            reasoning_content=reasoning_content,
        )
        turn = ModelTurn(
            text=text,
            reasoning_content=reasoning_content,
            tool_calls=[],
            finish_reason="reasoning_cap",
            usage=usage,
        )
        self._audit_response(turn, reasoning_content)
        return turn

    def _salvage_tool_calls(
        self, tool_parts: dict[int, dict[str, str]]
    ) -> list[ToolCall]:
        calls: list[ToolCall] = []
        for index in sorted(tool_parts)[: self.settings.max_stream_tool_calls]:
            part = tool_parts[index]
            if not part["id"] or not part["name"]:
                continue
            try:
                arguments = json.loads(part["arguments"] or "{}")
            except json.JSONDecodeError:
                continue
            if isinstance(arguments, dict):
                calls.append(ToolCall(id=part["id"], name=part["name"], arguments=arguments))
        return calls

    def _tool_call_limit_turn(
        self,
        usage: ModelUsage,
        tool_parts: dict[int, dict[str, str]],
        text: str = "",
        reasoning_content: str = "",
    ) -> ModelTurn:
        retained = self._salvage_tool_calls(tool_parts)
        self.observer.audit_event(
            "model.tool_call_limit",
            model=self.model,
            emitted_tool_calls=len(tool_parts),
            retained_tool_calls=len(retained),
            max_stream_tool_calls=self.settings.max_stream_tool_calls,
        )
        turn = ModelTurn(
            text=text,
            reasoning_content=reasoning_content,
            tool_calls=retained,
            finish_reason="tool_calls" if retained else "tool_call_limit",
            usage=usage,
        )
        self.observer.emit(
            "model.completed",
            finish_reason=turn.finish_reason,
            tool_calls=len(retained),
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )
        self._audit_response(turn, reasoning_content)
        return turn

    async def _call_once(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        timeout: float,
        effort: str,
        tool_choice: str | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> ModelTurn:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": self._marked_messages(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": self.profile.effective_max_output_tokens,
        }
        if (
            self.profile.supports_reasoning_effort
            and effort
            and not self._no_reasoning_effort
        ):
            kwargs["reasoning_effort"] = effort
        strict_tools = (
            self.settings.structured_output_mode != "off"
            and not self._strict_tools_unsupported
        )
        strict_skipped: list[str] = []
        if tools:
            request_tools = copy.deepcopy(tools)
            if strict_tools:
                for tool in request_tools:
                    function = tool.get("function")
                    if not isinstance(function, dict):
                        continue
                    name = str(function.get("name", "unknown"))
                    strict_schema = strictify_tool_schema(function.get("parameters", {}))
                    if strict_schema is None:
                        if self.settings.structured_output_mode == "strict":
                            raise ValueError(
                                f"Force Strict cannot represent tool schema safely: {name}"
                            )
                        strict_skipped.append(name)
                        continue
                    function["parameters"] = strict_schema
                    function["strict"] = True
            kwargs["tools"] = request_tools
            if not self._parallel_tool_calls_unsupported:
                kwargs["parallel_tool_calls"] = self.settings.parallel_tool_calls
            if tool_choice and tool_choice not in self._unsupported_tool_choices:
                kwargs["tool_choice"] = tool_choice
        if (
            response_format
            and self.settings.structured_output_mode != "off"
            and not self._response_format_unsupported
        ):
            kwargs["response_format"] = response_format
        self.observer.audit_event(
            "model.request",
            model=self.model,
            timeout_sec=timeout,
            structured_output_mode=self.settings.structured_output_mode,
            strict_tools=strict_tools,
            strict_tools_skipped=strict_skipped,
            response_format_enabled="response_format" in kwargs,
            request=kwargs,
        )
        loop = asyncio.get_running_loop()
        call_started_at = loop.time()
        reasoning_started_at: float | None = None
        async with asyncio.timeout(timeout):
            stream = await self.client.chat.completions.create(**kwargs)
            text_parts: list[str] = []
            reasoning_parts: list[str] = []
            tool_parts: dict[int, dict[str, str]] = {}
            finish_reason: str | None = None
            usage = ModelUsage()
            reasoning_chars = 0
            audit_reasoning: list[str] = []
            audit_content: list[str] = []
            last_stream_audit_at = call_started_at

            def flush_stream_audit() -> None:
                nonlocal last_stream_audit_at
                if not audit_reasoning and not audit_content:
                    return
                delta: dict[str, str] = {}
                if audit_reasoning:
                    delta["reasoning_content"] = "".join(audit_reasoning)
                    audit_reasoning.clear()
                if audit_content:
                    delta["content"] = "".join(audit_content)
                    audit_content.clear()
                self.observer.audit_event(
                    "model.stream_chunk",
                    chunk={"choices": [{"delta": delta}]},
                )
                last_stream_audit_at = loop.time()

            try:
                while True:
                    now = loop.time()
                    wait_timeout: float = self.settings.stream_idle_timeout_sec
                    time_cap = self.settings.reasoning_time_cap_sec
                    if time_cap > 0 and not tool_parts:
                        if not text_parts:
                            first_output_remaining = time_cap - (now - call_started_at)
                            if first_output_remaining <= 0:
                                return self._reasoning_cap_turn(
                                    usage,
                                    reasoning_chars,
                                    "first_output_timeout",
                                    "".join(text_parts),
                                    "".join(reasoning_parts),
                                )
                            wait_timeout = min(wait_timeout, first_output_remaining)
                        if reasoning_started_at is not None:
                            reasoning_remaining = time_cap - (now - reasoning_started_at)
                            if reasoning_remaining <= 0:
                                return self._reasoning_cap_turn(
                                    usage,
                                    reasoning_chars,
                                    "reasoning_timeout",
                                    "".join(text_parts),
                                    "".join(reasoning_parts),
                                )
                            wait_timeout = min(wait_timeout, reasoning_remaining)
                    try:
                        next_task = asyncio.create_task(stream.__anext__())
                        try:
                            done, _ = await asyncio.wait(
                                {next_task}, timeout=wait_timeout
                            )
                        except asyncio.CancelledError:
                            await _cancel_task_bounded(next_task, grace=0.1)
                            raise
                        if next_task not in done:
                            self.observer.audit_event(
                                "model.stream_idle_timeout",
                                model=self.model,
                                timeout_sec=wait_timeout,
                                reasoning_chars=reasoning_chars,
                            )
                            await _cancel_task_bounded(next_task, grace=0.1)
                            raise TimeoutError("Stream idle timeout")
                        chunk = await next_task
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        now = loop.time()
                        first_output_hit = (
                            not text_parts and now - call_started_at >= time_cap
                        )
                        reasoning_hit = (
                            reasoning_started_at is not None
                            and now - reasoning_started_at >= time_cap
                        )
                        if time_cap > 0 and not tool_parts and (first_output_hit or reasoning_hit):
                            trigger = (
                                "reasoning_timeout" if reasoning_hit else "first_output_timeout"
                            )
                            return self._reasoning_cap_turn(
                                usage,
                                reasoning_chars,
                                trigger,
                                "".join(text_parts),
                                "".join(reasoning_parts),
                            )
                        raise
                    chunk_usage = _field(chunk, "usage")
                    if chunk_usage is not None:
                        details = _field(chunk_usage, "prompt_tokens_details", {})
                        cached = _field(details, "cached_tokens", 0)
                        if cached is None:
                            cached = _field(chunk_usage, "cache_read_tokens", 0)
                        usage = ModelUsage(
                            input_tokens=_field(chunk_usage, "prompt_tokens", 0) or 0,
                            output_tokens=_field(chunk_usage, "completion_tokens", 0) or 0,
                            cache_read_tokens=cached or 0,
                        )
                    for choice in _field(chunk, "choices", []) or []:
                        delta = _field(choice, "delta")
                        if delta is None:
                            continue
                        audit_urgent = self.settings.audit_raw_stream and bool(
                            _field(delta, "tool_calls")
                            or _field(choice, "finish_reason")
                            or chunk_usage is not None
                        )
                        if audit_urgent:
                            flush_stream_audit()
                            self.observer.audit_event(
                                "model.stream_chunk", chunk=jsonable(chunk)
                            )
                        for reasoning_name in ("reasoning_content", "thinking", "reasoning"):
                            reasoning_delta = _field(delta, reasoning_name)
                            if isinstance(reasoning_delta, str) and reasoning_delta:
                                if reasoning_started_at is None:
                                    reasoning_started_at = loop.time()
                                reasoning_chars += len(reasoning_delta)
                                reasoning_parts.append(reasoning_delta)
                                if self.settings.audit_raw_stream and not audit_urgent:
                                    audit_reasoning.append(reasoning_delta)
                        content = _field(delta, "content")
                        if content:
                            text_parts.append(content)
                            # Visible output ends the current hidden-reasoning
                            # episode. Later reasoning chunks start a fresh timer.
                            reasoning_started_at = None
                            if self.settings.audit_raw_stream and not audit_urgent:
                                audit_content.append(content)
                        if (
                            self.settings.audit_raw_stream
                            and not audit_urgent
                            and loop.time() - last_stream_audit_at
                            >= self.settings.audit_raw_stream_interval_sec
                        ):
                            flush_stream_audit()
                        for item in _field(delta, "tool_calls", []) or []:
                            index = int(_field(item, "index", 0))
                            part = tool_parts.setdefault(
                                index, {"id": "", "name": "", "arguments": ""}
                            )
                            if _field(item, "id"):
                                part["id"] = _field(item, "id")
                            function = _field(item, "function")
                            if function is not None:
                                if _field(function, "name"):
                                    part["name"] = _field(function, "name")
                                if _field(function, "arguments"):
                                    part["arguments"] += _field(function, "arguments")
                            if len(tool_parts) > self.settings.max_stream_tool_calls:
                                return self._tool_call_limit_turn(
                                    usage,
                                    tool_parts,
                                    "".join(text_parts),
                                    "".join(reasoning_parts),
                                )
                        if _field(choice, "finish_reason"):
                            finish_reason = _field(choice, "finish_reason")
                        reasoning_cap = self.settings.reasoning_char_cap
                        time_cap = self.settings.reasoning_time_cap_sec
                        now = loop.time()
                        char_cap_hit = reasoning_cap > 0 and reasoning_chars >= reasoning_cap
                        time_cap_hit = time_cap > 0 and (
                            (not text_parts and now - call_started_at >= time_cap)
                            or (
                                reasoning_started_at is not None
                                and now - reasoning_started_at >= time_cap
                            )
                        )
                        if not tool_parts and not finish_reason and (char_cap_hit or time_cap_hit):
                            trigger = (
                                "reasoning_chars"
                                if char_cap_hit
                                else "reasoning_timeout"
                                if reasoning_started_at is not None
                                else "first_output_timeout"
                            )
                            return self._reasoning_cap_turn(
                                usage,
                                reasoning_chars,
                                trigger,
                                "".join(text_parts),
                                "".join(reasoning_parts),
                            )
            except BaseException as exc:
                if reasoning_parts:
                    self.observer.audit_event(
                        "model.reasoning_partial",
                        reasoning_chars=reasoning_chars,
                        reasoning_content="".join(reasoning_parts),
                        error_type=type(exc).__name__,
                        error=str(exc)[:500],
                    )
                raise
            finally:
                flush_stream_audit()
                await _close_stream_bounded(stream)

        if reasoning_chars:
            self.observer.emit(
                "model.reasoning",
                reasoning_chars=reasoning_chars,
                finish_reason=finish_reason,
            )
            self.observer.audit_event(
                "model.reasoning",
                reasoning_chars=reasoning_chars,
                finish_reason=finish_reason,
                reasoning_content="".join(reasoning_parts),
            )
        if finish_reason is None:
            raise IncompleteStream("Model stream missing finish_reason")
        is_length = finish_reason in {"length", "max_tokens"}
        tool_calls: list[ToolCall] = []
        try:
            for index in sorted(tool_parts):
                part = tool_parts[index]
                if not part["id"] or not part["name"]:
                    raise ModelProtocolError("Model tool call missing id or name", finish_reason)
                try:
                    arguments = json.loads(part["arguments"] or "{}")
                except json.JSONDecodeError as exc:
                    raise ModelProtocolError(
                        "Model tool arguments are not valid JSON", finish_reason
                    ) from exc
                if not isinstance(arguments, dict):
                    raise ModelProtocolError(
                        "Model tool arguments must be an object", finish_reason
                    )
                tool_calls.append(ToolCall(id=part["id"], name=part["name"], arguments=arguments))
        except ModelProtocolError:
            if is_length:
                # Truncated output budget: never fabricate a partial tool call.
                # Return the length marker so the loop can inject a recovery
                # prompt instead of treating the turn as a clean stop.
                turn = ModelTurn(
                    text="".join(text_parts),
                    reasoning_content="".join(reasoning_parts),
                    tool_calls=[],
                    finish_reason=finish_reason,
                    usage=usage,
                )
                self.observer.emit(
                    "model.completed",
                    finish_reason=finish_reason,
                    tool_calls=0,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                )
                self._audit_response(turn, "".join(reasoning_parts))
                return turn
            raise

        turn = ModelTurn(
            text="".join(text_parts),
            reasoning_content="".join(reasoning_parts),
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
        )
        self.observer.emit(
            "model.completed",
            finish_reason=finish_reason,
            tool_calls=len(tool_calls),
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )
        self._audit_response(turn, "".join(reasoning_parts))
        return turn

    async def close(self) -> None:
        close = getattr(self.client, "close", None)
        if close is not None:
            await close()
