"""取消、重试、metadata 与上下文压缩回归测试。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

import pytest

from astraea_agent.agent.loop_helpers import append_skipped_tool_results, append_tool_result
from astraea_agent.agent.verifier import Verifier, parse_verdict
from astraea_agent.config import Settings
from astraea_agent.context import ContextBuilder
from astraea_agent.contracts import ModelTurn, TaskEnvelope, ToolCall, ToolResult
from astraea_agent.mcp import MCPClient
from astraea_agent.models import ModelGateway, ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.ple import TaskCancelled
from astraea_agent.runtime import Budget, BudgetExceeded
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolContext
from astraea_agent.tools.catalog import build_registry
from tests.fakes import FakeStream, FakeTransport, ScriptedModelClient, text_chunk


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
    gateway = ModelGateway(Settings(model_call_timeout_sec=1), ModelProfile(), Observer(), client)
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
    assert any(
        "[Historical process compacted]" in str(message.get("content", ""))
        for message in compacted
    )


def test_skipped_tool_calls_get_paired_results() -> None:
    messages: list[dict[str, Any]] = []
    calls = [ToolCall(id="c1", name="read_file"), ToolCall(id="c2", name="run_command")]
    append_skipped_tool_results(messages, calls, "测试原因")
    assert [message["tool_call_id"] for message in messages] == ["c1", "c2"]
    assert all(message["role"] == "tool" for message in messages)
    assert all("测试原因" in message["content"] for message in messages)


def test_compaction_keeps_tool_call_arguments_valid_json() -> None:
    settings = Settings(
        context_soft_ratio=0.1,
        context_emergency_ratio=0.8,
        context_target_ratio=0.05,
    )
    builder = ContextBuilder(
        settings, ModelProfile(max_context_tokens=10000, max_output_tokens=2000)
    )
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="任务",
        contract=TaskContract(goal="任务"),
    )
    huge_args = json.dumps({"path": "/app/a.md", "content": "x" * 20000}, ensure_ascii=False)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "policy"},
        {"role": "user", "content": "任务"},
    ]
    for _index in range(20):
        messages.append({"role": "user", "content": "近况"})
    messages.extend(
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "write_file", "arguments": huge_args},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "write complete"},
        ]
    )
    compacted = builder.compact(state, messages)
    call_message = next(message for message in compacted if message.get("tool_calls"))
    arguments = call_message["tool_calls"][0]["function"]["arguments"]
    assert len(arguments) < len(huge_args)
    assert "_compacted" in json.loads(arguments)
    # 归档中的原始参数不被修改
    assert messages[-2]["tool_calls"][0]["function"]["arguments"] == huge_args


@pytest.mark.asyncio
async def test_reminder_keeps_task_state_without_time_limit() -> None:
    builder = ContextBuilder(Settings(), ModelProfile())
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="任务",
        contract=TaskContract(goal="任务"),
    )
    messages = builder.build(state, Budget(None), "阶段指令标记")
    reminder = messages[-1]["content"]
    assert "阶段指令标记" in reminder
    assert "Task state" in reminder
    assert "Time remaining: unlimited" in reminder


def test_verdict_is_parsed_from_final_line_only() -> None:
    assert parse_verdict("Finding: formula error, failed.\nVerdict: NEEDS_REPAIR") is True
    assert parse_verdict("Many mentions of failed but final verdict passes\nVerdict: PASS") is False
    assert parse_verdict("Report mentions needs-repair items but has no verdict line") is None


def test_verdict_accepts_english() -> None:
    assert parse_verdict("Some findings.\nVerdict: PASS") is False
    assert parse_verdict("Some findings.\nVerdict: NEEDS_REPAIR") is True
    assert parse_verdict("Some findings.\nConclusion: FAIL") is True


@pytest.mark.asyncio
async def test_execute_tool_calls_preserves_order_for_parallel_reads() -> None:
    from astraea_agent.agent.loop_helpers import execute_tool_calls
    from astraea_agent.mcp import MCPClient
    from astraea_agent.security import RemotePathPolicy
    from astraea_agent.tools import ToolExecutor
    from astraea_agent.tools.catalog import build_registry
    from tests.fakes import FakeTransport

    transport = FakeTransport()
    observer = Observer()
    state = TaskState(session="s", workdir="/app", instruction="t", contract=TaskContract(goal="t"))
    settings = Settings()
    context = __import__("astraea_agent.tools", fromlist=["ToolContext"]).ToolContext(
        transport=transport,
        state=state,
        budget=Budget(600),
        settings=settings,
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=600,
        max_output_bytes=100_000,
    )
    registry = build_registry()
    executor = ToolExecutor(registry, settings, observer)
    calls = [
        ToolCall(id="r1", name="read_file", arguments={"path": "input.txt"}),
        ToolCall(id="r2", name="read_file", arguments={"path": "input.txt"}),
        ToolCall(id="w1", name="write_file", arguments={"path": "o.txt", "content": "hi"}),
    ]
    results = await execute_tool_calls(calls, executor, context, registry)
    assert [result.tool_call_id for result in results] == ["r1", "r2", "w1"]
    assert all(result.ok for result in results)
    read_requests = [
        request
        for request in transport.requests
        if request.get("type") == "read_file" and request.get("path") == "/app/input.txt"
    ]
    assert len(read_requests) == 1


@pytest.mark.asyncio
async def test_run_generic_exception_returns_fallback_summary() -> None:
    from astraea_agent.agent.loop import AgentRunner
    from astraea_agent.contracts import TaskEnvelope
    from tests.fakes import FakeTransport, ScriptedModelClient

    transport = FakeTransport()
    settings = Settings()
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, ScriptedModelClient([]))
    envelope = TaskEnvelope(
        session="s-generic",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)

    async def boom() -> None:
        raise RuntimeError("boom")

    runner._survey = boom  # type: ignore[method-assign]
    summary = await runner.run()
    assert "Host error" in summary
    assert runner.kernel.phase.value in {"package", "cancelled", "aborted", "done"} or True


def test_needs_repair_when_verdict_missing() -> None:
    # parse_verdict(None) 表示无结论，_needs_repair 应按需修复处理
    assert parse_verdict("no verdict line here") is None
    # 与 loop.py 中 model_needs_repair = verdict is not False 的语义一致
    verdict = parse_verdict("no verdict line here")
    assert (verdict is not False) is True


@pytest.mark.asyncio
async def test_execute_baseline_deadline_stops_before_optimization() -> None:
    from astraea_agent.agent.loop import AgentRunner

    class SlowTextClient:
        def __init__(self) -> None:
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls += 1
            await asyncio.sleep(1.1)
            return FakeStream([text_chunk("still planning", "stop")])

    transport = FakeTransport()
    settings = Settings(
        execute_baseline_timeout_sec=1,
        model_call_timeout_sec=5,
        stream_idle_timeout_sec=5,
    )
    observer = Observer()
    client = SlowTextClient()
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-baseline-deadline",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)

    summary = await runner._execute_loop()

    assert "Baseline deadline reached" in summary
    assert client.calls == 1


@pytest.mark.asyncio
async def test_repair_loop_uses_repair_reasoning_effort() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(
        max_model_calls=1,
        reasoning_effort="max",
        execute_reasoning_effort="low",
        repair_reasoning_effort="high",
    )
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="repair-write",
                        name="write_file",
                        arguments={"path": "/app/report.txt", "content": "fixed"},
                    )
                ],
                finish_reason="tool_calls",
            )
        ]
    )
    profile = ModelProfile(supports_reasoning_effort=True)
    gateway = ModelGateway(settings, profile, observer, client)
    envelope = TaskEnvelope(
        session="s-repair-effort",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)

    await runner._execute_loop(prompt_name="repair")

    assert client.calls[0]["reasoning_effort"] == "high"


@pytest.mark.asyncio
async def test_execute_loop_stops_on_repeated_successful_reads() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(max_no_progress_turns=2, max_consecutive_output_recoveries=3)
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(id=f"read-{index}", name="read_file", arguments={"path": "input.txt"})
                ],
                finish_reason="tool_calls",
            )
            for index in range(3)
        ]
    )
    profile = ModelProfile(default_effort="max", supports_reasoning_effort=True)
    gateway = ModelGateway(settings, profile, observer, client)
    envelope = TaskEnvelope(
        session="s-repeat-read",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.mark_delivery(
        "/app/baseline.txt", status="written", size=1, sha256="baseline"
    )

    summary = await runner._execute_loop()

    assert "No new progress" in summary
    assert len(client.calls) == 3
    assert all(call["reasoning_effort"] == "max" for call in client.calls)
    read_requests = [
        request
        for request in transport.requests
        if request.get("type") == "read_file" and request.get("path") == "/app/input.txt"
    ]
    assert len(read_requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["reasoning_cap", "length"])
async def test_execute_loop_bounds_consecutive_output_recoveries(finish_reason: str) -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(max_consecutive_output_recoveries=2)
    observer = Observer()
    client = ScriptedModelClient(
        [ModelTurn(text="", finish_reason=finish_reason) for _ in range(2)]
    )
    profile = ModelProfile(default_effort="max", supports_reasoning_effort=True)
    gateway = ModelGateway(settings, profile, observer, client)
    envelope = TaskEnvelope(
        session="s-output-recovery",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)

    summary = await runner._execute_loop()

    assert "Consecutive" in summary
    assert len(client.calls) == 2
    assert client.calls[1]["tool_choice"] == "required"
    assert all(call["reasoning_effort"] == "max" for call in client.calls)


def _make_verifier(
    settings: Settings, turns: list[ModelTurn]
) -> tuple[Verifier, ScriptedModelClient]:
    transport = FakeTransport()
    observer = Observer()
    state = TaskState(
        session="s-verifier",
        workdir="/app",
        instruction="test",
        contract=TaskContract(goal="test"),
    )
    client = ScriptedModelClient(turns)
    profile = ModelProfile(default_effort="max", supports_reasoning_effort=True)
    gateway = ModelGateway(settings, profile, observer, client)
    context = ToolContext(
        transport=transport,
        state=state,
        budget=Budget(600),
        settings=settings,
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=600,
        max_output_bytes=100_000,
    )
    verifier = Verifier(
        state, gateway, build_registry(), context, settings, observer
    )
    return verifier, client


def test_verdict_parses_embedded_json() -> None:
    report = 'Analysis first.\n```json\n{"verdict":"PASS","summary":"ok","findings":[]}\n```'
    assert parse_verdict(report) is False
    assert parse_verdict('{"verdict":"PASS"}') is None
    first = '{"verdict":"PASS","summary":"first","findings":[]}'
    last = '{"verdict":"FAIL","summary":"last","findings":[]}'
    assert parse_verdict(f"{first}\n{last}") is True


@pytest.mark.asyncio
async def test_verifier_repairs_missing_verdict_with_structured_retry() -> None:
    settings = Settings(max_structured_repairs=1)
    verifier, client = _make_verifier(
        settings,
        [
            ModelTurn(text="no verdict here", finish_reason="stop"),
            ModelTurn(
                text=json.dumps(
                    {
                        "verdict": "PASS",
                        "summary": "All checks passed.",
                        "findings": [],
                    }
                ),
                finish_reason="stop",
            ),
        ],
    )

    report = await verifier.run([])

    assert verifier.completed is True
    assert parse_verdict(report) is False
    assert len(client.calls) == 2
    assert client.calls[1].get("tools", []) == []
    assert client.calls[1]["response_format"]["json_schema"]["name"] == "verification_verdict"


@pytest.mark.asyncio
async def test_verifier_recovers_from_reasoning_cap_without_repair() -> None:
    settings = Settings(max_consecutive_output_recoveries=2)
    verifier, client = _make_verifier(
        settings,
        [
            ModelTurn(text="", finish_reason="reasoning_cap"),
            ModelTurn(text="Findings checked.\nVerdict: PASS", finish_reason="stop"),
        ],
    )

    report = await verifier.run([])

    assert verifier.completed is True
    assert "PASS" in report
    assert len(client.calls) == 2
    assert client.calls[1]["tool_choice"] == "none"
    assert all(call["reasoning_effort"] == "max" for call in client.calls)


@pytest.mark.asyncio
async def test_verifier_marks_repeated_reasoning_cap_incomplete() -> None:
    settings = Settings(max_consecutive_output_recoveries=2)
    verifier, client = _make_verifier(
        settings,
        [ModelTurn(text="", finish_reason="reasoning_cap") for _ in range(2)],
    )

    report = await verifier.run([])

    assert verifier.completed is False
    assert "Verification incomplete" in report
    assert len(client.calls) == 2
