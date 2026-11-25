"""OpenAI Chat Completions streaming gateway."""

from __future__ import annotations

import asyncio
import copy
import json
import os
from typing import Any

from openai import AsyncOpenAI

from ..audit import jsonable
from ..config import Settings
from ..contracts import ModelTurn, ModelUsage, ToolCall
from ..observability import Observer
from ..ple import TaskCancelled
from ..runtime import Budget, BudgetExceeded
from .profiles import ModelProfile


class ModelProtocolError(RuntimeError):
    """Model response cannot be converted to the internal contract."""


class IncompleteStream(RuntimeError):
    """Streaming response ended abnormally."""


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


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
        )
        self._model_calls = 0

    def _marked_messages(self, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        marked = copy.deepcopy(messages)
        if not self.profile.explicit_cache:
            return marked
        for index in {0, len(marked) - 1}:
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
    def _shrink_for_overflow(
        messages: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Emergency context-overflow shrink: keep system + last 5 messages."""
        if len(messages) <= 6:
            shrunk = copy.deepcopy(messages)
            for message in shrunk:
                if isinstance(message.get("content"), str):
                    message["content"] = message["content"][:500]
            return shrunk
        head = copy.deepcopy(messages[:1])
        tail = copy.deepcopy(messages[-5:])
        for message in head + tail:
            if isinstance(message.get("content"), str) and len(message["content"]) > 2000:
                message["content"] = message["content"][:2000]
        return head + tail

    async def call(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        budget: Budget,
        effort: str | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> ModelTurn:
        budget.ensure_active()
        self._model_calls += 1
        if self._model_calls > self.settings.max_model_calls:
            raise BudgetExceeded("Model-call budget exhausted")

        timeout = budget.clipped_timeout(self.settings.model_call_timeout_sec, reserve=5)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        request_messages = messages
        for attempt in range(3):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise BudgetExceeded("Model-call total deadline reached")
            call_task = asyncio.create_task(
                self._call_once(
                    request_messages,
                    tools,
                    remaining,
                    effort or self.profile.default_effort,
                )
            )
            cancel_task = (
                asyncio.create_task(cancel_event.wait()) if cancel_event is not None else None
            )
            wait_set: set[asyncio.Task[Any]] = {call_task}
            if cancel_task is not None:
                wait_set.add(cancel_task)
            try:
                done, _ = await asyncio.wait(wait_set, return_when=asyncio.FIRST_COMPLETED)
                if cancel_task is not None and cancel_task in done:
                    call_task.cancel()
                    await asyncio.gather(call_task, return_exceptions=True)
                    raise TaskCancelled("Cancelled by evaluator")
                return await call_task
            except (TaskCancelled, BudgetExceeded):
                raise
            except Exception as exc:
                remaining = deadline - loop.time()
                if (
                    self._is_context_overflow(exc)
                    and attempt < 2
                    and remaining > 0
                    and request_messages is messages
                ):
                    # Context overflow: retry once after emergency shrink.
                    self.observer.audit_event(
                        "model.context_recovery",
                        model=self.model,
                        attempt=attempt + 1,
                        error=str(exc)[:500],
                    )
                    request_messages = self._shrink_for_overflow(messages)
                    continue
                if isinstance(exc, ModelProtocolError) and attempt < 2 and remaining > 0:
                    # Format error: feed reason back for retry (request-scoped, unarchived).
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
                if attempt == 2 or not self._is_transient(exc) or remaining <= 0:
                    self.observer.audit_event(
                        "model.error",
                        model=self.model,
                        attempt=attempt + 1,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                    if remaining <= 0 and self._is_transient(exc):
                        raise BudgetExceeded("Model-call total deadline reached") from exc
                    raise
                delay = min(2**attempt, 8, remaining)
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
                if not call_task.done():
                    call_task.cancel()
                await asyncio.gather(call_task, return_exceptions=True)
                if cancel_task is not None and not cancel_task.done():
                    cancel_task.cancel()
                    await asyncio.gather(cancel_task, return_exceptions=True)
        raise RuntimeError("Model retry logic did not complete")

    async def _call_once(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        timeout: float,
        effort: str,
    ) -> ModelTurn:
        kwargs: dict[str, Any] = {
            "model": self.model,
            "messages": self._marked_messages(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
            "max_tokens": self.profile.max_output_tokens,
        }
        if self.profile.supports_reasoning_effort:
            kwargs["reasoning_effort"] = effort
        if tools:
            kwargs["tools"] = tools
        self.observer.audit_event(
            "model.request",
            model=self.model,
            timeout_sec=timeout,
            request=kwargs,
        )
        async with asyncio.timeout(timeout):
            stream = await self.client.chat.completions.create(**kwargs)
            text_parts: list[str] = []
            tool_parts: dict[int, dict[str, str]] = {}
            finish_reason: str | None = None
            usage = ModelUsage()
            try:
                while True:
                    try:
                        chunk = await asyncio.wait_for(
                            stream.__anext__(),
                            timeout=self.settings.stream_idle_timeout_sec,
                        )
                    except StopAsyncIteration:
                        break
                    if self.settings.audit_raw_stream:
                        self.observer.audit_event("model.stream_chunk", chunk=jsonable(chunk))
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
                        content = _field(delta, "content")
                        if content:
                            text_parts.append(content)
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
                        if _field(choice, "finish_reason"):
                            finish_reason = _field(choice, "finish_reason")
            finally:
                close = _field(stream, "close")
                if close is not None:
                    await close()

        if finish_reason is None:
            raise IncompleteStream("Model stream missing finish_reason")
        tool_calls: list[ToolCall] = []
        for index in sorted(tool_parts):
            part = tool_parts[index]
            if not part["id"] or not part["name"]:
                raise ModelProtocolError("Model tool call missing id or name")
            try:
                arguments = json.loads(part["arguments"] or "{}")
            except json.JSONDecodeError as exc:
                raise ModelProtocolError("Model tool arguments are not valid JSON") from exc
            if not isinstance(arguments, dict):
                raise ModelProtocolError("Model tool arguments must be an object")
            tool_calls.append(ToolCall(id=part["id"], name=part["name"], arguments=arguments))

        turn = ModelTurn(
            text="".join(text_parts),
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
        self.observer.audit_event(
            "model.response",
            model=self.model,
            response=turn.model_dump(),
        )
        return turn

    async def close(self) -> None:
        close = getattr(self.client, "close", None)
        if close is not None:
            await close()
