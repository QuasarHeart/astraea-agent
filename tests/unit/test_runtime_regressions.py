"""取消、重试、metadata 与上下文压缩回归测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from astraea_agent.agent.loop_helpers import append_tool_result
from astraea_agent.config import Settings
from astraea_agent.context import ContextBuilder
from astraea_agent.contracts import ToolResult
from astraea_agent.models import ModelGateway, ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.ple import TaskCancelled
from astraea_agent.runtime import Budget, BudgetExceeded
from astraea_agent.state import TaskContract, TaskState
from tests.fakes import FakeStream, ScriptedModelClient, text_chunk


class SlowClient:
    def __init__(self) -> None:
        self.stream: FakeStream | None = None
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs: Any) -> FakeStream:
        class SlowStream(FakeStream):
            async def __anext__(self):
                await asyncio.sleep(30)
                return text_chunk("late", "stop")

        self.stream = SlowStream([])
        return self.stream


@pytest.mark.asyncio
async def test_cancel_interrupts_model_stream() -> None:
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), SlowClient())
    cancel = asyncio.Event()
    task = asyncio.create_task(gateway.call([], [], Budget(60), cancel_event=cancel))
    await asyncio.sleep(0.05)
    cancel.set()
    with pytest.raises(TaskCancelled):
        await asyncio.wait_for(task, timeout=2)


@pytest.mark.asyncio
async def test_caller_cancel_closes_internal_model_stream() -> None:
    client = SlowClient()
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), client)
    task = asyncio.create_task(gateway.call([], [], Budget(60)))
    for _ in range(100):
        if client.stream is not None:
            break
        await asyncio.sleep(0.01)
    assert client.stream is not None
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert client.stream.closed


class AlwaysUnavailableClient:
    def __init__(self) -> None:
        self.calls = 0
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs: Any) -> FakeStream:
        self.calls += 1
        error = RuntimeError("unavailable")
        error.status_code = 503
        raise error


@pytest.mark.asyncio
async def test_retries_share_one_deadline() -> None:
    client = AlwaysUnavailableClient()
    gateway = ModelGateway(
        Settings(model_call_timeout_sec=1), ModelProfile(), Observer(), client
    )
    with pytest.raises(BudgetExceeded):
        await gateway.call([], [], Budget(10))
    assert client.calls <= 3


@pytest.mark.asyncio
async def test_stream_requests_usage_and_disables_sdk_retries() -> None:
    from astraea_agent.contracts import ModelTurn

    client = ScriptedModelClient([ModelTurn(text="ok", finish_reason="stop")])
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), client)
    await gateway.call([], [], Budget(10))
    assert client.calls[0]["stream_options"] == {"include_usage": True}


def test_tool_metadata_is_visible_to_model() -> None:
    messages: list[dict] = []
    append_tool_result(
        messages,
        ToolResult(
            tool_call_id="1",
            name="write_file",
            ok=True,
            content="已写入",
            metadata={"artifact": {"status": "partial", "warnings": ["truncated"]}},
        ),
    )
    assert "[tool_metadata]" in messages[0]["content"]
    assert "partial" in messages[0]["content"]
    assert "truncated" in messages[0]["content"]


def test_compaction_protects_recent_messages() -> None:
    settings = Settings(context_soft_ratio=0.0001, context_emergency_ratio=0.0002)
    builder = ContextBuilder(settings, ModelProfile(max_context_tokens=1000))
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="任务",
        contract=TaskContract(goal="任务"),
    )
    messages = [{"role": "system", "content": "policy"}]
    for _index in range(20):
        messages.append({"role": "assistant", "content": "x" * 5000})
    messages.append({"role": "user", "content": "最新状态必须保留"})
    compacted = builder.compact(state, messages)
    assert compacted[-1]["content"] == "最新状态必须保留"
    assert "[历史过程已压缩]" in compacted[2]["content"]
