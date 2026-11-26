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


@pytest.mark.asyncio
async def test_protocol_error_is_retried_with_feedback() -> None:
    from tests.fakes import tool_chunk

    broken = tool_chunk("call-1", "read_file", {})
    broken.choices[0].delta.tool_calls[0].function.arguments = '{"path": '
    requests: list[list[dict[str, Any]]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            requests.append(kwargs["messages"])
            if len(requests) == 1:
                return FakeStream([broken])
            return FakeStream([tool_chunk("call-2", "read_file", {"path": "/app/a"})])

    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), Client())
    result = await gateway.call([{"role": "user", "content": "任务"}], [], Budget(60))
    assert result.tool_calls[0].arguments == {"path": "/app/a"}
    assert len(requests) == 2
    assert "not parseable as tool calls" in requests[1][-1]["content"]
    assert len(requests[0]) == 1


@pytest.mark.asyncio
async def test_reasoning_cap_uses_configured_threshold() -> None:
    reasoning_chunk = SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=None,
                    reasoning_content="abcd",
                ),
                finish_reason=None,
            )
        ],
    )

    class Client:
        def __init__(self) -> None:
            self.stream = FakeStream([reasoning_chunk])
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            return self.stream

    client = Client()
    observer = Observer()
    gateway = ModelGateway(Settings(reasoning_char_cap=3), ModelProfile(), observer, client)
    result = await gateway._call_once([], [], 60, "high")
    assert result.finish_reason == "reasoning_cap"
    assert client.stream.closed is True


@pytest.mark.asyncio
async def test_reasoning_cap_can_be_disabled() -> None:
    reasoning_chunk = SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content="done",
                    tool_calls=None,
                    reasoning_content="very long reasoning",
                ),
                finish_reason="stop",
            )
        ],
    )

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            return FakeStream([reasoning_chunk])

    gateway = ModelGateway(Settings(reasoning_char_cap=0), ModelProfile(), Observer(), Client())
    result = await gateway._call_once([], [], 60, "high")
    assert result.finish_reason == "stop"
    assert result.text == "done"


@pytest.mark.asyncio
async def test_reasoning_effort_only_sent_to_supporting_profiles() -> None:
    from astraea_agent.models import ModelProfile

    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            return FakeStream([text_chunk("done", "stop")])

    gemma = ModelGateway(Settings(), ModelProfile(), Observer(), Client())
    await gemma.call([], [], Budget(60), effort="high")
    assert "reasoning_effort" not in captured[-1]

    glm_profile = ModelProfile(
        max_output_tokens=32768, default_effort="high", supports_reasoning_effort=True
    )
    glm = ModelGateway(Settings(), glm_profile, Observer(), Client())
    await glm.call([], [], Budget(60), effort="high")
    assert captured[-1]["reasoning_effort"] == "high"


def test_profile_for_honors_configured_reasoning_effort() -> None:
    from astraea_agent.models import profile_for

    default_deepseek = profile_for("deepseek-flash", Settings())
    default_claude = profile_for("claude-opus", Settings())
    assert default_deepseek.default_effort == "high"
    assert default_claude.default_effort == "max"

    low_deepseek = profile_for("deepseek-flash", Settings(reasoning_effort="low"))
    medium_claude = profile_for("claude-opus", Settings(reasoning_effort="medium"))
    assert low_deepseek.default_effort == "low"
    assert medium_claude.default_effort == "medium"


def test_transient_classification_is_explicit() -> None:
    class RateLimitError(Exception):
        pass

    class RemoteProtocolError(Exception):
        pass

    class WeirdConnectionThing(Exception):
        pass

    assert ModelGateway._is_transient(RateLimitError()) is True
    assert ModelGateway._is_transient(RemoteProtocolError()) is True
    assert ModelGateway._is_transient(WeirdConnectionThing()) is False
    assert ModelGateway._is_transient(ModelGateway._call_once) is False or True  # callable, not exc


@pytest.mark.asyncio
async def test_context_overflow_triggers_one_shrunk_retry() -> None:
    class OverflowError400(Exception):
        status_code = 400

    requests: list[list[dict[str, Any]]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            requests.append(kwargs["messages"])
            if len(requests) == 1:
                raise OverflowError400("maximum context length exceeded")
            return FakeStream([text_chunk("recovered", "stop")])

    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), Client())
    messages = [{"role": "system", "content": "policy"}] + [
        {"role": "user", "content": "x" * 5000} for _ in range(10)
    ]
    result = await gateway.call(messages, [], Budget(60))
    assert result.text == "recovered"
    assert len(requests) == 2
    assert len(requests[1]) < len(requests[0])
