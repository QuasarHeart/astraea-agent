"""模型流式解析与错误分类测试。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from astraea_agent.config import Settings
from astraea_agent.contracts import ModelTurn, ToolCall
from astraea_agent.models import IncompleteStream, ModelGateway, ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from tests.fakes import FakeStream, ScriptedModelClient, text_chunk


def test_local_model_name_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTRAEA_MODEL_NAME", "local-test-model")
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), ScriptedModelClient([]))
    assert gateway.model == "local-test-model"


@pytest.mark.asyncio
async def test_streamed_tool_call_is_assembled() -> None:
    turn = ModelTurn(
        tool_calls=[ToolCall(id="call-1", name="read_file", arguments={"path": "/app/a"})],
        finish_reason="tool_calls",
    )
    client = ScriptedModelClient([turn])
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), client)
    result = await gateway.call([], [], Budget(60))
    assert result.tool_calls[0].name == "read_file"
    assert result.tool_calls[0].arguments == {"path": "/app/a"}


@pytest.mark.asyncio
async def test_incomplete_stream_is_rejected() -> None:
    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            return FakeStream([text_chunk("partial")])

    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), Client())
    with pytest.raises(IncompleteStream):
        await gateway._call_once([], [], 60, "medium")


@pytest.mark.asyncio
async def test_bad_request_is_not_retried() -> None:
    class BadRequest(Exception):
        status_code = 400

    class Client:
        def __init__(self) -> None:
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls += 1
            raise BadRequest("bad request")

    client = Client()
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), client)
    with pytest.raises(BadRequest):
        await gateway.call([], [], Budget(60))
    assert client.calls == 1
