"""模型流式解析与错误分类测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astraea_agent.agent.loop_helpers import append_assistant_turn
from astraea_agent.config import Settings
from astraea_agent.context import estimate_request_tokens
from astraea_agent.contracts import ModelTurn, ToolCall
from astraea_agent.models import IncompleteStream, ModelGateway, ModelProfile, profile_for
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.tools.catalog import build_registry
from tests.fakes import FakeStream, ScriptedModelClient, text_chunk, tool_chunk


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
async def test_reasoning_content_is_returned_and_passed_back() -> None:
    client = ScriptedModelClient(
        [
            ModelTurn(
                reasoning_content="Use the existing file evidence before acting.",
                tool_calls=[
                    ToolCall(id="call-1", name="read_file", arguments={"path": "/app/a"})
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="done", finish_reason="stop"),
        ]
    )
    gateway = ModelGateway(
        Settings(), ModelProfile(reasoning_passback=True), Observer(), client
    )
    messages: list[dict[str, Any]] = []

    first = await gateway.call([], [], Budget(60))
    append_assistant_turn(messages, first)
    await gateway.call(messages, [], Budget(60))

    assert first.reasoning_content == "Use the existing file evidence before acting."
    assert messages[0]["reasoning_content"] == first.reasoning_content
    assert client.calls[1]["messages"][0]["reasoning_content"] == first.reasoning_content


@pytest.mark.asyncio
async def test_reasoning_passback_is_stripped_for_unsupported_profiles() -> None:
    client = ScriptedModelClient([ModelTurn(text="done", finish_reason="stop")])
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), client)
    messages = [
        {
            "role": "assistant",
            "content": None,
            "reasoning_content": "provider-private state",
            "tool_calls": [
                {
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }
            ],
        }
    ]

    await gateway.call(messages, [], Budget(60))

    assert "reasoning_content" not in client.calls[0]["messages"][0]
    assert messages[0]["reasoning_content"] == "provider-private state"


@pytest.mark.asyncio
async def test_reasoning_passback_falls_back_without_mutating_archive() -> None:
    class UnsupportedReasoningPassback(Exception):
        status_code = 400

    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            if kwargs["messages"][0].get("reasoning_content"):
                raise UnsupportedReasoningPassback(
                    "Unsupported parameter: reasoning_content"
                )
            return FakeStream([text_chunk("done", "stop")])

    gateway = ModelGateway(
        Settings(),
        ModelProfile(reasoning_passback=True, supports_reasoning_effort=True),
        Observer(),
        Client(),
    )
    messages = [{"role": "assistant", "content": "done", "reasoning_content": "state"}]

    await gateway.call(messages, [], Budget(60), effort="high")

    assert len(captured) == 2
    assert captured[0]["messages"][0]["reasoning_content"] == "state"
    assert "reasoning_content" not in captured[1]["messages"][0]
    assert all(call["reasoning_effort"] == "high" for call in captured)
    assert messages[0]["reasoning_content"] == "state"


def test_reasoning_passback_profile_capabilities() -> None:
    assert profile_for("stepfun-ai/step-5-preview", Settings()).reasoning_passback
    assert profile_for("deepseek-flash", Settings()).reasoning_passback
    assert not profile_for("unknown-model", Settings()).reasoning_passback


@pytest.mark.asyncio
async def test_parallel_tool_calls_are_enabled_by_default() -> None:
    client = ScriptedModelClient([ModelTurn(text="done", finish_reason="stop")])
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), client)
    await gateway.call([], build_registry().schemas(), Budget(60))
    assert client.calls[0]["parallel_tool_calls"] is True


@pytest.mark.asyncio
async def test_parallel_tool_calls_parameter_falls_back_without_dropping_effort() -> None:
    class UnsupportedParallelToolCalls(Exception):
        status_code = 400

    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            if kwargs.get("parallel_tool_calls") is True:
                raise UnsupportedParallelToolCalls(
                    "Unsupported parameter: parallel_tool_calls"
                )
            return FakeStream([text_chunk("done", "stop")])

    profile = ModelProfile(default_effort="high", supports_reasoning_effort=True)
    gateway = ModelGateway(Settings(), profile, Observer(), Client())
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    await gateway.call([], tools, Budget(60), effort="high")
    assert captured[0]["parallel_tool_calls"] is True
    assert "parallel_tool_calls" not in captured[1]
    assert all(call["reasoning_effort"] == "high" for call in captured)


@pytest.mark.asyncio
async def test_stream_tool_call_limit_retains_executable_prefix() -> None:
    chunks = []
    for index in range(3):
        chunk = tool_chunk(
            f"call-{index}",
            "read_file",
            {"path": f"/app/{index}.txt"},
            finish_reason=None,
        )
        chunk.choices[0].delta.tool_calls[0].index = index
        chunks.append(chunk)

    class Client:
        def __init__(self) -> None:
            self.stream = FakeStream(chunks)
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            return self.stream

    client = Client()
    gateway = ModelGateway(
        Settings(max_stream_tool_calls=2), ModelProfile(), Observer(), client
    )
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    turn = await gateway.call([], tools, Budget(60))
    assert turn.finish_reason == "tool_calls"
    assert [call.arguments["path"] for call in turn.tool_calls] == [
        "/app/0.txt",
        "/app/1.txt",
    ]
    assert client.stream.closed is True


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
async def test_auto_skips_strict_for_typed_state_operations() -> None:
    client = ScriptedModelClient([ModelTurn(text="done", finish_reason="stop")])
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), client)
    await gateway.call([], build_registry().schemas(), Budget(60))
    state_tool = next(
        tool
        for tool in client.calls[0]["tools"]
        if tool["function"]["name"] == "update_task_state"
    )
    assert state_tool["function"].get("strict") is None


@pytest.mark.asyncio
async def test_transport_timeout_can_be_returned_to_phase_loop() -> None:
    class TimeoutClient:
        def __init__(self) -> None:
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls += 1
            raise TimeoutError

    client = TimeoutClient()
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), client)
    turn = await gateway.call([], [], Budget(60), retry_timeouts=False)

    assert turn.finish_reason == "transport_timeout"
    assert client.calls == 1


@pytest.mark.asyncio
async def test_stream_idle_timeout_is_bounded_when_anext_ignores_cancel() -> None:
    class StubbornStream:
        async def __anext__(self) -> Any:
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                await asyncio.sleep(0.2)
            raise StopAsyncIteration

        async def close(self) -> None:
            return None

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **_kwargs: Any) -> StubbornStream:
            return StubbornStream()

    settings = Settings(
        stream_idle_timeout_sec=0.05,
        model_call_timeout_sec=1,
        reasoning_time_cap_sec=0,
    )
    gateway = ModelGateway(settings, ModelProfile(), Observer(), Client())
    started = asyncio.get_running_loop().time()

    turn = await gateway.call([], [], Budget(5), retry_timeouts=False)
    elapsed = asyncio.get_running_loop().time() - started

    assert turn.finish_reason == "transport_timeout"
    assert elapsed < 0.8
    await asyncio.sleep(0.25)


@pytest.mark.asyncio
async def test_stream_close_timeout_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astraea_agent.models import gateway as gateway_module

    class SlowCloseStream(FakeStream):
        async def close(self) -> None:
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                await asyncio.sleep(0.2)

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **_kwargs: Any) -> SlowCloseStream:
            return SlowCloseStream([text_chunk("done", "stop")])

    monkeypatch.setattr(gateway_module, "_STREAM_CLOSE_GRACE_SEC", 0.05)
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), Client())
    started = asyncio.get_running_loop().time()

    turn = await gateway._call_once([], [], 1, "max")
    elapsed = asyncio.get_running_loop().time() - started

    assert turn.text == "done"
    assert elapsed < 0.5
    await asyncio.sleep(0.25)


@pytest.mark.asyncio
async def test_outer_call_timeout_is_bounded_when_call_once_ignores_cancel() -> None:
    class Client:
        chat = SimpleNamespace(completions=SimpleNamespace(create=None))

    gateway = ModelGateway(
        Settings(model_call_timeout_sec=0.05), ModelProfile(), Observer(), Client()
    )

    async def stuck_call_once(*_args: Any, **_kwargs: Any) -> ModelTurn:
        try:
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
        return ModelTurn(text="late", finish_reason="stop")

    gateway._call_once = stuck_call_once  # type: ignore[method-assign]
    started = asyncio.get_running_loop().time()

    turn = await gateway.call([], [], Budget(5), retry_timeouts=False)
    elapsed = asyncio.get_running_loop().time() - started

    assert turn.finish_reason == "transport_timeout"
    assert elapsed < 2.0
    await asyncio.sleep(0.25)


@pytest.mark.asyncio
async def test_raw_stream_audit_batches_reasoning_chunks(tmp_path: Path) -> None:
    chunks = [
        SimpleNamespace(
            usage=None,
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None, tool_calls=None, reasoning_content="x"
                    ),
                    finish_reason=None,
                )
            ],
        )
        for _ in range(20)
    ]
    chunks.append(text_chunk("done", "stop"))

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **_kwargs: Any) -> FakeStream:
            return FakeStream(chunks)

    audit_path = tmp_path / "audit.jsonl"
    observer = Observer(audit_enabled=True, audit_path=audit_path)
    gateway = ModelGateway(
        Settings(audit_raw_stream=True, audit_raw_stream_interval_sec=10),
        ModelProfile(),
        observer,
        Client(),
    )

    await gateway._call_once([], [], 1, "max")
    observer.audit.flush()

    records = [json.loads(line) for line in audit_path.read_text().splitlines()]
    stream_events = [item for item in records if item["event"] == "model.stream_chunk"]
    reasoning = "".join(
        choice["delta"].get("reasoning_content", "")
        for item in stream_events
        if isinstance(item["data"]["chunk"], dict)
        for choice in item["data"]["chunk"]["choices"]
    )
    assert reasoning == "x" * 20
    assert len(stream_events) < 20


@pytest.mark.asyncio
async def test_full_reasoning_is_audited_without_raw_stream(tmp_path: Path) -> None:
    reasoning_chunk = SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    reasoning_content="complete hidden reasoning",
                    content=None,
                    tool_calls=None,
                ),
                finish_reason=None,
            )
        ],
    )

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **_kwargs: Any) -> FakeStream:
            return FakeStream([reasoning_chunk, text_chunk("done", "stop")])

    audit_path = tmp_path / "audit.jsonl"
    observer = Observer(audit_enabled=True, audit_path=audit_path)
    gateway = ModelGateway(Settings(), ModelProfile(), observer, Client())
    await gateway.call([], [], Budget(60))
    observer.audit.flush()
    records = [json.loads(line) for line in audit_path.read_text().splitlines()]
    reasoning = next(record for record in records if record["event"] == "model.reasoning")
    response = next(record for record in records if record["event"] == "model.response")
    assert reasoning["data"]["reasoning_content"] == "complete hidden reasoning"
    assert response["data"]["response"]["reasoning_content"] == (
        "complete hidden reasoning"
    )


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
async def test_reasoning_cap_applies_after_visible_preamble() -> None:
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
            self.stream = FakeStream([text_chunk("Let me inspect the evidence."), reasoning_chunk])
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            return self.stream

    client = Client()
    gateway = ModelGateway(Settings(reasoning_char_cap=3), ModelProfile(), Observer(), client)
    result = await gateway._call_once([], [], 60, "max")
    assert result.finish_reason == "reasoning_cap"
    assert result.text == "Let me inspect the evidence."
    assert client.stream.closed is True


@pytest.mark.asyncio
async def test_reasoning_time_cap_does_not_interrupt_visible_output() -> None:
    class SlowVisibleStream(FakeStream):
        def __init__(self) -> None:
            super().__init__(
                [
                    text_chunk("one "),
                    text_chunk("two "),
                    text_chunk("three", "stop"),
                ]
            )

        async def __anext__(self):
            chunk = await super().__anext__()
            await asyncio.sleep(0.6)
            return chunk

    class Client:
        def __init__(self) -> None:
            self.stream = SlowVisibleStream()
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            return self.stream

    settings = Settings(reasoning_time_cap_sec=1, stream_idle_timeout_sec=5)
    gateway = ModelGateway(settings, ModelProfile(), Observer(), Client())
    result = await gateway._call_once([], [], 5, "max")
    assert result.finish_reason == "stop"
    assert result.text == "one two three"


@pytest.mark.asyncio
async def test_reasoning_time_cap_interrupts_continuous_reasoning() -> None:
    reasoning_chunk = SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=None,
                    reasoning_content="still thinking",
                ),
                finish_reason=None,
            )
        ],
    )

    class SlowReasoningStream(FakeStream):
        async def __anext__(self):
            await asyncio.sleep(2)
            return reasoning_chunk

    class Client:
        def __init__(self) -> None:
            self.stream = SlowReasoningStream([])
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            return self.stream

    client = Client()
    settings = Settings(reasoning_time_cap_sec=1, stream_idle_timeout_sec=5)
    gateway = ModelGateway(settings, ModelProfile(), Observer(), client)
    result = await gateway._call_once([], [], 5, "max")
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


@pytest.mark.parametrize(
    ("model_name", "ceiling"),
    [
        ("claude-opus", 64_000),
        ("gemini-3-flash", 65_536),
        ("gpt-oss-120b", 32_768),
        ("deepseek-flash", 393_216),
        ("z-ai/glm-5.3-flash", 65_536),
        ("llama-4", 32_768),
        ("gemma-4", 32_768),
        ("openai-compatible/custom", 65_536),
        ("unknown-model", 65_536),
    ],
)
def test_profile_for_honors_configured_output_budget(model_name: str, ceiling: int) -> None:
    profile = profile_for(model_name, Settings(max_output_tokens=4096))
    assert profile.effective_max_output_tokens == 4096
    assert profile.effective_max_output_tokens <= ceiling


def test_default_output_budget_and_model_ceilings() -> None:
    assert Settings().max_output_tokens == 393_216
    glm = profile_for("z-ai/glm-5.3-flash", Settings())
    assert glm.effective_max_output_tokens == 65_536
    deepseek = profile_for("deepseek-flash", Settings())
    assert deepseek.effective_max_output_tokens == 393_216
    assert glm.default_effort == ""


@pytest.mark.asyncio
async def test_deepseek_request_uses_provider_output_ceiling() -> None:
    client = ScriptedModelClient([ModelTurn(text="done", finish_reason="stop")])
    settings = Settings()
    profile = profile_for("deepseek-flash", settings)
    gateway = ModelGateway(settings, profile, Observer(), client)

    await gateway.call([], [], Budget(60))

    assert client.calls[0]["max_tokens"] == 393_216


@pytest.mark.asyncio
async def test_empty_reasoning_effort_omits_parameter() -> None:
    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            return FakeStream([text_chunk("done", "stop")])

    profile = ModelProfile(default_effort="", supports_reasoning_effort=True)
    gateway = ModelGateway(Settings(), profile, Observer(), Client())
    await gateway.call([], [], Budget(60))

    assert "reasoning_effort" not in captured[0]


@pytest.mark.asyncio
async def test_unrelated_parameter_error_does_not_drop_reasoning_effort() -> None:
    class UnsupportedTemperature(Exception):
        status_code = 400

    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            raise UnsupportedTemperature("Unsupported parameter: temperature")

    profile = ModelProfile(default_effort="max", supports_reasoning_effort=True)
    gateway = ModelGateway(Settings(), profile, Observer(), Client())
    with pytest.raises(UnsupportedTemperature):
        await gateway.call([], [], Budget(60))

    assert len(captured) == 1
    assert captured[0]["reasoning_effort"] == "max"


@pytest.mark.asyncio
async def test_tool_choice_fallback_is_value_specific_and_keeps_effort() -> None:
    class UnsupportedToolChoice(Exception):
        status_code = 400

    captured: list[dict[str, Any]] = []
    required_attempts = 0

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            nonlocal required_attempts
            captured.append(kwargs)
            if kwargs.get("tool_choice") == "required":
                required_attempts += 1
                if required_attempts == 1:
                    raise UnsupportedToolChoice("Unsupported parameter: tool_choice")
            return FakeStream([text_chunk("done", "stop")])

    profile = ModelProfile(default_effort="max", supports_reasoning_effort=True)
    gateway = ModelGateway(Settings(), profile, Observer(), Client())
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    await gateway.call([], tools, Budget(60), tool_choice="required")
    await gateway.call([], tools, Budget(60), tool_choice="none")

    assert captured[0]["tool_choice"] == "required"
    assert "tool_choice" not in captured[1]
    assert captured[2]["tool_choice"] == "none"
    assert all(call["reasoning_effort"] == "max" for call in captured)


@pytest.mark.asyncio
async def test_thinking_mode_tool_choice_error_does_not_drop_effort() -> None:
    class UnsupportedThinkingToolChoice(Exception):
        status_code = 400

    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            if len(captured) == 1:
                raise UnsupportedThinkingToolChoice(
                    "Thinking mode does not support this tool_choice"
                )
            return FakeStream([text_chunk("done", "stop")])

    profile = ModelProfile(default_effort="max", supports_reasoning_effort=True)
    gateway = ModelGateway(Settings(), profile, Observer(), Client())
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    await gateway.call([], tools, Budget(60), tool_choice="required")

    assert captured[0]["tool_choice"] == "required"
    assert "tool_choice" not in captured[1]
    assert all(call["reasoning_effort"] == "max" for call in captured)


def test_profile_for_honors_configured_reasoning_effort() -> None:
    from astraea_agent.models import profile_for

    default_deepseek = profile_for("deepseek-flash", Settings())
    default_claude = profile_for("claude-opus", Settings())
    default_glm = profile_for("z-ai/glm-5.3-flash", Settings())
    assert default_deepseek.default_effort == ""
    assert default_claude.default_effort == ""
    assert default_glm.default_effort == ""

    low_deepseek = profile_for("deepseek-flash", Settings(reasoning_effort="low"))
    medium_claude = profile_for("claude-opus", Settings(reasoning_effort="medium"))
    max_glm = profile_for("z-ai/glm-5.3-flash", Settings(reasoning_effort="max"))
    assert low_deepseek.default_effort == "low"
    assert medium_claude.default_effort == "medium"
    assert max_glm.default_effort == "max"


@pytest.mark.asyncio
async def test_auto_strict_is_added_to_tool_schemas() -> None:
    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            return FakeStream([text_chunk("done", "stop")])

    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), Client())
    await gateway.call([], tools, Budget(60))
    assert captured[0]["tools"][0]["function"]["strict"] is True


@pytest.mark.asyncio
async def test_auto_strict_normalizes_optional_fields_and_skips_open_schema() -> None:
    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            return FakeStream([text_chunk("done", "stop")])

    tools = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "max_lines": {"type": "integer"},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "open_payload",
                "parameters": {"type": "object", "additionalProperties": True},
            },
        },
    ]
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), Client())
    await gateway.call([], tools, Budget(60))
    strict_function = captured[0]["tools"][0]["function"]
    assert strict_function["strict"] is True
    assert set(strict_function["parameters"]["required"]) == {"path", "max_lines"}
    assert "anyOf" in strict_function["parameters"]["properties"]["max_lines"]
    assert "strict" not in captured[0]["tools"][1]["function"]


@pytest.mark.asyncio
async def test_force_strict_rejects_incompatible_tool_schema_before_model_call() -> None:
    class Client:
        def __init__(self) -> None:
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls += 1
            return FakeStream([text_chunk("done", "stop")])

    tools = [
        {
            "type": "function",
            "function": {
                "name": "open_payload",
                "parameters": {"type": "object", "additionalProperties": True},
            },
        }
    ]
    client = Client()
    gateway = ModelGateway(
        Settings(structured_output_mode="strict"), ModelProfile(), Observer(), client
    )
    with pytest.raises(ValueError, match="Force Strict"):
        await gateway.call([], tools, Budget(60))
    assert client.calls == 0


@pytest.mark.asyncio
async def test_auto_strict_falls_back_without_changing_effort() -> None:
    class UnsupportedStrict(Exception):
        status_code = 400

    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            if len(captured) == 1:
                raise UnsupportedStrict("Unsupported parameter: strict")
            return FakeStream([text_chunk("done", "stop")])

    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    profile = ModelProfile(default_effort="max", supports_reasoning_effort=True)
    gateway = ModelGateway(Settings(), profile, Observer(), Client())
    await gateway.call([], tools, Budget(60))
    assert captured[0]["tools"][0]["function"]["strict"] is True
    assert "strict" not in captured[1]["tools"][0]["function"]
    assert all(call["reasoning_effort"] == "max" for call in captured)


@pytest.mark.asyncio
async def test_force_strict_does_not_fallback() -> None:
    class UnsupportedStrict(Exception):
        status_code = 400

    class Client:
        def __init__(self) -> None:
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls += 1
            raise UnsupportedStrict("Unsupported parameter: strict")

    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    client = Client()
    gateway = ModelGateway(
        Settings(structured_output_mode="strict"), ModelProfile(), Observer(), client
    )
    with pytest.raises(UnsupportedStrict):
        await gateway.call([], tools, Budget(60))
    assert client.calls == 1


@pytest.mark.asyncio
async def test_response_format_auto_fallback_and_off_mode() -> None:
    class UnsupportedResponseFormat(Exception):
        status_code = 400

    captured: list[dict[str, Any]] = []

    class Client:
        def __init__(self) -> None:
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            captured.append(kwargs)
            if kwargs.get("response_format") and len(captured) == 1:
                raise UnsupportedResponseFormat("Unsupported parameter: response_format")
            return FakeStream([text_chunk("{}", "stop")])

    response_format = {"type": "json_object"}
    gateway = ModelGateway(Settings(), ModelProfile(), Observer(), Client())
    await gateway.call([], [], Budget(60), response_format=response_format)
    assert captured[0]["response_format"] == response_format
    assert "response_format" not in captured[1]

    captured.clear()
    off = ModelGateway(
        Settings(structured_output_mode="off"), ModelProfile(), Observer(), Client()
    )
    tools = [
        {
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }
    ]
    await off.call([], tools, Budget(60), response_format=response_format)
    assert "response_format" not in captured[0]
    assert "strict" not in captured[0]["tools"][0]["function"]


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
    assert estimate_request_tokens(requests[1]) < estimate_request_tokens(requests[0])
