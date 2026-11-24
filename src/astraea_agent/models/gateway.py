"""OpenAI Chat Completions 流式网关。"""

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
    """模型响应无法转换为内部契约。"""


class IncompleteStream(RuntimeError):
    """流式响应未正常结束。"""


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

    @staticmethod
    def _is_transient(exc: Exception) -> bool:
        status = getattr(exc, "status_code", None)
        if status is not None:
            return status == 429 or 500 <= status <= 599
        if isinstance(exc, (TimeoutError, ConnectionError, OSError, IncompleteStream)):
            return True
        name = type(exc).__name__.lower()
        return any(marker in name for marker in ("connection", "timeout", "stream", "ratelimit"))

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
            raise BudgetExceeded("模型调用预算已耗尽")

        timeout = budget.clipped_timeout(self.settings.model_call_timeout_sec, reserve=5)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        for attempt in range(3):
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise BudgetExceeded("模型调用总截止时间已到")
            call_task = asyncio.create_task(
                self._call_once(
                    messages,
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
                    raise TaskCancelled("评测端取消")
                return await call_task
            except (TaskCancelled, BudgetExceeded):
                raise
            except Exception as exc:
                remaining = deadline - loop.time()
                if attempt == 2 or not self._is_transient(exc) or remaining <= 0:
                    self.observer.audit_event(
                        "model.error",
                        model=self.model,
                        attempt=attempt + 1,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
                    if remaining <= 0 and self._is_transient(exc):
                        raise BudgetExceeded("模型调用总截止时间已到") from exc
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
        raise RuntimeError("模型重试逻辑未完成")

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
            "reasoning_effort": effort,
        }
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
            raise IncompleteStream("模型流缺少 finish_reason")
        tool_calls: list[ToolCall] = []
        for index in sorted(tool_parts):
            part = tool_parts[index]
            if not part["id"] or not part["name"]:
                raise ModelProtocolError("模型工具调用缺少 id 或 name")
            try:
                arguments = json.loads(part["arguments"] or "{}")
            except json.JSONDecodeError as exc:
                raise ModelProtocolError("模型工具参数不是合法 JSON") from exc
            if not isinstance(arguments, dict):
                raise ModelProtocolError("模型工具参数必须是对象")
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
