"""OpenAI Chat Completions 流式网关。"""

from __future__ import annotations

import asyncio
import copy
import json
import os
from typing import Any

from openai import AsyncOpenAI

from ..config import Settings
from ..contracts import ModelTurn, ModelUsage, ToolCall
from ..observability import Observer
from ..runtime import Budget
from .profiles import ModelProfile


class ModelProtocolError(RuntimeError):
    """模型响应无法转换为内部契约。"""


class IncompleteStream(RuntimeError):
    """流式响应未正常结束。"""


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
        self.model = os.environ.get("MODEL_NAME", "unknown-model")
        self.client = client or AsyncOpenAI(
            base_url=os.environ.get("MODEL_BASE_URL") or os.environ.get("OPENAI_BASE_URL"),
            api_key=os.environ.get("MODEL_API_KEY") or os.environ.get("OPENAI_API_KEY"),
        )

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
    ) -> ModelTurn:
        budget.ensure_active()
        timeout = budget.clipped_timeout(self.settings.model_call_timeout_sec, reserve=5)
        for attempt in range(3):
            try:
                return await asyncio.wait_for(
                    self._call_once(
                        messages, tools, timeout, effort or self.profile.default_effort
                    ),
                    timeout=timeout + 5,
                )
            except Exception as exc:
                if attempt == 2 or not self._is_transient(exc):
                    raise
                delay = min(2**attempt, 8)
                self.observer.emit(
                    "model.retry",
                    attempt=attempt + 1,
                    delay_sec=delay,
                    error=type(exc).__name__,
                )
                await asyncio.sleep(delay)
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
            "max_tokens": self.profile.max_output_tokens,
            "reasoning_effort": effort,
        }
        if tools:
            kwargs["tools"] = tools
        stream = await self.client.chat.completions.create(**kwargs)
        text_parts: list[str] = []
        tool_parts: dict[int, dict[str, str]] = {}
        finish_reason: str | None = None
        usage = ModelUsage()
        try:
            while True:
                try:
                    chunk = await asyncio.wait_for(
                        stream.__anext__(), timeout=self.settings.stream_idle_timeout_sec
                    )
                except StopAsyncIteration:
                    break
                chunk_usage = getattr(chunk, "usage", None)
                if chunk_usage is not None:
                    usage = ModelUsage(
                        input_tokens=getattr(chunk_usage, "prompt_tokens", 0) or 0,
                        output_tokens=getattr(chunk_usage, "completion_tokens", 0) or 0,
                        cache_read_tokens=getattr(chunk_usage, "cache_read_tokens", 0) or 0,
                    )
                for choice in getattr(chunk, "choices", []) or []:
                    delta = getattr(choice, "delta", None)
                    if delta is None:
                        continue
                    if getattr(delta, "content", None):
                        text_parts.append(delta.content)
                    for item in getattr(delta, "tool_calls", None) or []:
                        index = int(getattr(item, "index", 0))
                        part = tool_parts.setdefault(index, {"id": "", "name": "", "arguments": ""})
                        if getattr(item, "id", None):
                            part["id"] = item.id
                        function = getattr(item, "function", None)
                        if function is not None:
                            if getattr(function, "name", None):
                                part["name"] = function.name
                            if getattr(function, "arguments", None):
                                part["arguments"] += function.arguments
                    if getattr(choice, "finish_reason", None):
                        finish_reason = choice.finish_reason
        finally:
            close = getattr(stream, "close", None)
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

        self.observer.emit(
            "model.completed",
            finish_reason=finish_reason,
            tool_calls=len(tool_calls),
            input_tokens=usage.input_tokens,
            output_tokens=usage.output_tokens,
        )
        return ModelTurn(
            text="".join(text_parts),
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=usage,
        )
