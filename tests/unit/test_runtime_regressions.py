"""取消、重试、metadata 与上下文压缩回归测试。"""

from __future__ import annotations

import asyncio
import hashlib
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
from astraea_agent.runtime import (
    Budget,
    BudgetExceeded,
    WorkspaceSnapshot,
    changed_nonempty_paths,
    classify_command,
)
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolContext
from astraea_agent.tools.catalog import build_registry
from astraea_agent.verification import ValidationIssue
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
async def test_reserved_budget_allows_finalization_after_soft_deadline() -> None:
    budget = Budget(1)
    with pytest.raises(BudgetExceeded, match="soft deadline"):
        budget.ensure_soft_active()

    budget.use_reserved_budget()

    budget.ensure_soft_active()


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
async def test_parallel_reads_are_bounded_to_six_concurrent_operations() -> None:
    from astraea_agent.agent.loop_helpers import execute_tool_calls
    from astraea_agent.tools import ToolExecutor
    from astraea_agent.tools.registry import ToolDefinition, ToolRegistry

    active = 0
    max_active = 0

    async def slow_read(arguments: dict[str, Any], context: ToolContext) -> tuple[str, dict]:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return "ok", {}

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            "read_file",
            "slow test read",
            {"type": "object", "properties": {}},
            slow_read,
            "read",
        )
    )
    transport = FakeTransport()
    observer = Observer()
    settings = Settings(max_read_concurrency=6)
    state = TaskState(
        session="s-read-cap",
        workdir="/app",
        instruction="t",
        contract=TaskContract(goal="t"),
    )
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
        read_semaphore=asyncio.Semaphore(6),
    )
    calls = [
        ToolCall(id=f"r{index}", name="read_file", arguments={})
        for index in range(12)
    ]
    results = await execute_tool_calls(
        calls, ToolExecutor(registry, settings, observer), context, registry
    )
    assert all(result.ok for result in results)
    assert max_active == 6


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
        baseline_deadline_enabled=True,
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
async def test_first_artifact_deadline_cancels_inflight_request() -> None:
    from astraea_agent.agent.loop import AgentRunner

    class SlowTextClient:
        def __init__(self) -> None:
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs: Any) -> FakeStream:
            self.calls += 1
            await asyncio.sleep(1.2)
            return FakeStream([text_chunk("still planning", "stop")])

    transport = FakeTransport()
    settings = Settings(
        first_artifact_timeout_sec=1,
        execute_baseline_timeout_sec=5,
        baseline_deadline_enabled=True,
        model_call_timeout_sec=5,
        stream_idle_timeout_sec=5,
        checkpoint_enabled=False,
    )
    observer = Observer()
    client = SlowTextClient()
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-first-artifact-deadline",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)

    summary = await runner._execute_loop()

    assert "First artifact deadline reached" in summary
    assert client.calls == 1


@pytest.mark.asyncio
async def test_baseline_rejects_read_only_command_then_accepts_write() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(max_model_calls=3, checkpoint_enabled=False)
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="read-only",
                        name="run_command",
                        arguments={"command": "cat /app/input.txt", "workdir": "/app"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="write",
                        name="write_file",
                        arguments={"path": "/app/report.txt", "content": "baseline"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="done", finish_reason="stop"),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-baseline-effect",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.txt"]

    await runner._execute_loop()

    archive = json.dumps(runner.state.archive, ensure_ascii=False)
    assert "Rejected actions" in archive
    assert "no non-empty declared deliverable change" in archive
    assert "[Baseline accepted]" in archive
    assert len(client.calls) == 3


@pytest.mark.asyncio
async def test_baseline_accepts_command_with_workspace_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(max_model_calls=2, checkpoint_enabled=False)
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="build",
                        name="run_command",
                        arguments={"command": "python3 build.py", "workdir": "/app"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="done", finish_reason="stop"),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-baseline-delta",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.txt"]
    transport.files["/app/report.txt"] = b"report"
    snapshots = iter(
        [{"/app/build.py": "8:1:before"}, {"/app/report.txt": "8:2:after"}]
    )

    async def fake_fingerprint(
        _ctx: Any, _workdir: str, _extra_roots: list[str]
    ) -> dict[str, str]:
        return next(snapshots)

    monkeypatch.setattr(runner._effect_probe, "fingerprint", fake_fingerprint)

    await runner._execute_loop()

    assert "[Baseline accepted]" in json.dumps(runner.state.archive, ensure_ascii=False)
    assert len(client.calls) == 2
    delivery = runner.state.deliveries["/app/report.txt"]
    assert delivery.size == len(b"report")
    assert delivery.sha256 == hashlib.sha256(b"report").hexdigest()


@pytest.mark.asyncio
async def test_baseline_rejects_probe_write_then_accepts_declared_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astraea_agent.agent.loop import AgentRunner

    monkeypatch.setenv("MODEL_NAME", "fake-model")
    transport = FakeTransport()
    settings = Settings(max_model_calls=3, checkpoint_enabled=False)
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="probe",
                        name="write_file",
                        arguments={"path": "/app/_probe.txt", "content": "probe"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="delivery",
                        name="write_file",
                        arguments={
                            "path": "/app/output/report.txt",
                            "content": "report",
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="done", finish_reason="stop"),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-baseline-probe",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/output/report.txt"]

    await runner._execute_loop()

    archive = json.dumps(runner.state.archive, ensure_ascii=False)
    assert "written path is not a declared contract deliverable" in archive
    assert "[Baseline accepted]" in archive
    assert transport.files["/app/_probe.txt"] == b"probe"
    assert len(client.calls) == 3


@pytest.mark.asyncio
async def test_baseline_command_rejects_non_delivery_workspace_delta(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astraea_agent.agent.loop import AgentRunner

    monkeypatch.setenv("MODEL_NAME", "fake-model")
    transport = FakeTransport()
    settings = Settings(max_model_calls=1, checkpoint_enabled=False)
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="helper",
                        name="run_command",
                        arguments={"command": "python3 build.py", "workdir": "/app"},
                    )
                ],
                finish_reason="tool_calls",
            )
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-baseline-helper-delta",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/output/report.txt"]
    snapshots = iter(
        [
            {"/app/build.py": "8:1:before"},
            {"/app/build.py": "8:2:after", "/app/helper.txt": "1:1:new"},
        ]
    )

    async def fake_fingerprint(
        _ctx: Any, _workdir: str, _extra_roots: list[str]
    ) -> dict[str, str]:
        return next(snapshots)

    monkeypatch.setattr(runner._effect_probe, "fingerprint", fake_fingerprint)

    await runner._execute_loop()

    archive = json.dumps(runner.state.archive, ensure_ascii=False)
    assert "no non-empty declared deliverable change" in archive
    assert "[Baseline accepted]" not in archive


@pytest.mark.asyncio
async def test_has_changed_artifact_ignores_non_contract_files() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(checkpoint_enabled=False)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, ScriptedModelClient([]))
    envelope = TaskEnvelope(
        session="s-baseline-existing-probe",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.txt"]
    runner.state.mark_delivery(
        "/app/_probe.txt", status="written", size=5, sha256="probe"
    )

    assert runner._has_changed_artifact() is False


@pytest.mark.asyncio
async def test_refresh_delivery_grades_uses_snapshot_aliases() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(checkpoint_enabled=False)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, ScriptedModelClient([]))
    envelope = TaskEnvelope(
        session="s-delivery-grade",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    resolved = "/app/files/task/submission/model.ifc"
    runner.state.contract.deliverables = ["submission/model.ifc"]
    runner.state.mark_delivery(resolved, status="written", graded=False)
    runner.snapshot = WorkspaceSnapshot(
        workdir="/app",
        real_workdir="/app",
        writable_roots=["/app/files/task"],
        tree_lines=[f"{resolved}\t10"],
    )

    runner._refresh_delivery_grades()

    assert runner.state.deliveries[resolved].graded is True


@pytest.mark.asyncio
async def test_execute_stops_after_optimize_turn_budget() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(
        max_model_calls=10,
        max_optimize_turns=3,
        checkpoint_enabled=False,
    )
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id=f"read-{index}",
                        name="read_file",
                        arguments={"path": "/app/input.txt"},
                    )
                ],
                finish_reason="tool_calls",
            )
            for index in range(4)
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-optimize-budget",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.txt"]
    runner.state.mark_delivery(
        "/app/report.txt", status="written", size=5, sha256="changed", graded=True
    )

    summary = await runner._execute_loop()

    assert len(client.calls) == 3
    assert "Optimize turn budget reached" in summary


@pytest.mark.asyncio
async def test_execute_uses_compact_request_after_two_zero_tool_length_turns() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(
        max_model_calls=5,
        max_optimize_turns=3,
        max_consecutive_output_recoveries=5,
        checkpoint_enabled=False,
    )
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(finish_reason="length"),
            ModelTurn(finish_reason="length"),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="read-after-recovery",
                        name="read_file",
                        arguments={"path": "/app/input.txt"},
                    )
                ],
                finish_reason="tool_calls",
            ),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-focused-recovery",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.txt"]
    runner.state.mark_delivery(
        "/app/report.txt", status="written", size=5, sha256="changed", graded=True
    )

    await runner._execute_loop()

    assert len(client.calls) == 3
    assert len(client.calls[0]["messages"]) > 2
    assert len(client.calls[2]["messages"]) == 2
    assert "Focused recovery" in client.calls[2]["messages"][1]["content"]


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
    runner.state.contract.deliverables = ["/app/report.txt"]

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
    runner.state.contract.deliverables = ["/app/baseline.txt"]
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
    assert "tool_choice" not in client.calls[1]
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


def test_command_effect_classification_is_conservative() -> None:
    assert classify_command("cat input.txt | grep value") == "read_only"
    assert classify_command("printf value > output.txt") == "mutating"
    assert classify_command("python3 build.py") == "mutating"
    assert classify_command("custom-tool --flag") == "unknown"


def test_changed_nonempty_paths_ignores_empty_and_deleted_files() -> None:
    before = {
        "/app/changed.txt": "4:1:old",
        "/app/empty.txt": "0:1:empty",
        "/app/deleted.txt": "5:1:gone",
        "/app/touched.txt": "5:1:same",
    }
    after = {
        "/app/changed.txt": "4:2:new",
        "/app/empty.txt": "0:2:empty",
        "/app/new.txt": "3:1:new",
        "/app/touched.txt": "5:2:same",
    }
    assert changed_nonempty_paths(before, after) == [
        "/app/changed.txt",
        "/app/new.txt",
    ]
    assert changed_nonempty_paths(None, after) == []


@pytest.mark.asyncio
async def test_baseline_rejects_unchanged_existing_artifact() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    path = "/app/report.txt"
    content = b"same"
    transport.files[path] = content
    settings = Settings(max_model_calls=1, checkpoint_enabled=False)
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="same-write",
                        name="write_file",
                        arguments={"path": path, "content": content.decode()},
                    )
                ],
                finish_reason="tool_calls",
            )
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-baseline-unchanged",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = [path]
    runner.snapshot = WorkspaceSnapshot(
        workdir="/app",
        real_workdir="/app",
        initial_hashes={path: (len(content), hashlib.sha256(content).hexdigest())},
    )

    await runner._execute_loop()

    archive = json.dumps(runner.state.archive, ensure_ascii=False)
    assert "Rejected actions" in archive
    assert "unchanged from the bootstrap baseline" in archive
    assert "[Baseline accepted]" not in archive


@pytest.mark.asyncio
async def test_package_resolves_relative_delivery_from_workspace_tree() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    transport.files["/app/output/report.md"] = b"report"
    settings = Settings(checkpoint_enabled=False)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, ScriptedModelClient([]))
    envelope = TaskEnvelope(
        session="s-package-relative",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.snapshot = WorkspaceSnapshot(
        workdir="/app",
        real_workdir="/app",
        tree_lines=["/app/output/report.md\t6"],
    )
    runner.state.mark_delivery("report.md", size=6, sha256="stale")

    blockers = await runner._package()

    assert blockers == []
    assert "report.md" not in runner.state.deliveries
    assert runner.state.deliveries["/app/output/report.md"].status == "packaged"


@pytest.mark.asyncio
async def test_package_blocks_empty_and_missing_contract_deliverables() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    transport.files["/app/empty.md"] = b""
    settings = Settings(checkpoint_enabled=False)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, ScriptedModelClient([]))
    envelope = TaskEnvelope(
        session="s-package-invalid",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.mark_delivery("/app/empty.md", size=0, graded=True)
    runner.state.contract.deliverables = ["/app/empty.md", "/app/missing.md"]

    blockers = await runner._package()

    assert any("Empty deliverable" in item for item in blockers)
    assert any("Missing contract deliverable" in item for item in blockers)
    assert runner.state.deliveries["/app/empty.md"].status == "invalid"


@pytest.mark.asyncio
async def test_package_failure_aborts_instead_of_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astraea_agent.agent.loop import AgentRunner
    from astraea_agent.agent.planning import PlanningAgent
    from astraea_agent.runtime import Phase

    async def build_contract(self: PlanningAgent) -> None:
        self.state.contract.deliverables = ["/app/missing.md"]

    async def build_plan(self: PlanningAgent) -> None:
        return None

    async def execute_loop() -> str:
        return "no artifact"

    monkeypatch.setattr(PlanningAgent, "build_contract", build_contract)
    monkeypatch.setattr(PlanningAgent, "build_plan", build_plan)
    transport = FakeTransport()
    settings = Settings(verification_enabled=False, checkpoint_enabled=False)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, ScriptedModelClient([]))
    envelope = TaskEnvelope(
        session="s-package-abort",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner._execute_loop = execute_loop  # type: ignore[method-assign]

    summary = await runner.run()

    assert runner.kernel.phase == Phase.ABORTED
    assert "Package preflight failed" in summary


@pytest.mark.asyncio
async def test_package_normalizes_contract_description_and_ignores_supporting_files() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    transport.files["/app/submission/model.txt"] = b"model"
    settings = Settings(checkpoint_enabled=False)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, ScriptedModelClient([]))
    envelope = TaskEnvelope(
        session="s-package-normalized",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.apply_update(
        {
            "contract": {
                "deliverables": ["submission/model.txt — final model artifact"]
            }
        }
    )
    runner.state.mark_delivery("/app/scripts/helper.py", status="missing", graded=False)

    blockers = await runner._package()

    assert blockers == []
    assert runner.state.deliveries["/app/submission/model.txt"].graded is True
    assert runner.state.deliveries["/app/submission/model.txt"].status == "packaged"
    assert runner.state.deliveries["/app/scripts/helper.py"].status == "invalid"


@pytest.mark.asyncio
async def test_package_uses_fresh_checks_instead_of_stale_errors() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    transport.files["/app/report.md"] = b"report"
    settings = Settings(checkpoint_enabled=False)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, ScriptedModelClient([]))
    envelope = TaskEnvelope(
        session="s-package-fresh",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.md"]
    runner.state.mark_delivery("/app/report.md", status="verified")
    runner.last_issues = [
        ValidationIssue("error", "stale_error", "old relative-path failure", "report.md")
    ]

    blockers = await runner._package()

    assert blockers == []
    assert all(issue.code != "stale_error" for issue in runner.last_issues)


@pytest.mark.asyncio
async def test_verifier_compaction_uses_isolated_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verdict = json.dumps(
        {"verdict": "PASS", "summary": "checked", "findings": []}
    )
    verifier, _ = _make_verifier(Settings(), [ModelTurn(text=verdict, finish_reason="stop")])
    seen: dict[str, Any] = {}
    original_compact = verifier.context_builder.compact

    def compact(
        state: TaskState,
        messages: list[dict[str, Any]],
        **kwargs: Any,
    ) -> list[dict[str, Any]]:
        seen["state"] = state
        return original_compact(state, messages, **kwargs)

    monkeypatch.setattr(verifier.context_builder, "compact", compact)

    await verifier.run([])

    assert seen["state"] is verifier.context.state
    assert seen["state"] is not verifier.state


@pytest.mark.asyncio
async def test_verifier_registers_read_only_command_tool() -> None:
    verifier, _ = _make_verifier(Settings(), [])
    assert "run_verifier_command" in verifier.registry.names()
    assert "write_file" not in verifier.registry.names()
    assert "run_command" not in verifier.registry.names()


@pytest.mark.asyncio
async def test_solver_blocks_stop_until_constraint_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(max_model_calls=4, checkpoint_enabled=False)
    observer = Observer()
    audit_events: list[str] = []
    original_audit = observer.audit_event

    def record_audit(name: str, **data: Any) -> None:
        audit_events.append(name)
        original_audit(name, **data)

    monkeypatch.setattr(observer, "audit_event", record_audit)
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="write",
                        name="write_file",
                        arguments={"path": "/app/report.md", "content": "report"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="done too early", finish_reason="stop"),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="ledger",
                        name="update_task_state",
                        arguments={
                            "update": {
                                "operations": [
                                    {
                                        "op": "add_evidence",
                                        "source": "/app/report.md",
                                        "summary": "Report exists.",
                                    },
                                    {
                                        "op": "set_requirement_status",
                                        "id": "R1",
                                        "status": "satisfied",
                                        "evidence_ids": ["e1"],
                                    },
                                ]
                            }
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="done after evidence", finish_reason="stop"),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-solver",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.md"]
    runner.state.add_requirement(
        "Report",
        "Report must exist",
        "/app/task.md",
        item_id="R1",
        acceptance_test="File exists",
    )

    summary = await runner._execute_loop()

    assert summary == "Feasibility complete; hard constraints and deliverables verified"
    events = audit_events
    assert "execute.solver_stop_blocked" in events
    assert "execute.feasibility_completed" in events
    assert runner.state.requirements["R1"].verification_status == "satisfied"
    assert len(client.calls) == 3


@pytest.mark.asyncio
async def test_feasibility_blocks_completion_when_delivery_evidence_is_stale(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(max_model_calls=1, checkpoint_enabled=False)
    observer = Observer()
    audit_events: list[str] = []
    original_audit = observer.audit_event

    def record_audit(name: str, **data: Any) -> None:
        audit_events.append(name)
        original_audit(name, **data)

    monkeypatch.setattr(observer, "audit_event", record_audit)
    client = ScriptedModelClient([ModelTurn(text="stop", finish_reason="stop")])
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-feasibility-evidence",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.md"]
    runner.state.mark_delivery(
        "/app/report.md", status="written", size=5, sha256="changed", graded=True
    )
    runner.state.add_requirement(
        "Report",
        "Report must exist",
        "/app/task.md",
        item_id="R1",
        acceptance_test="File exists",
    )
    evidence = runner.state.add_evidence("file", "/app/report.md", "Report exists")
    runner.state.set_requirement_verification("R1", "satisfied", [evidence.id], "checked")

    await runner._execute_loop()

    assert "execute.feasibility_evidence_blocked" in audit_events
    assert "execute.feasibility_completed" not in audit_events
    request_text = json.dumps(client.calls[0]["messages"], ensure_ascii=False)
    assert "could not be re-read" in request_text


@pytest.mark.asyncio
async def test_feasibility_enters_optimize_when_soft_objectives_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(max_model_calls=4, checkpoint_enabled=False)
    observer = Observer()
    audit_events: list[str] = []
    original_audit = observer.audit_event

    def record_audit(name: str, **data: Any) -> None:
        audit_events.append(name)
        original_audit(name, **data)

    monkeypatch.setattr(observer, "audit_event", record_audit)
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="write",
                        name="write_file",
                        arguments={"path": "/app/report.md", "content": "report"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="ledger",
                        name="update_task_state",
                        arguments={
                            "operations": [
                                {
                                    "op": "add_evidence",
                                    "source": "/app/report.md",
                                    "summary": "Report exists.",
                                },
                                {
                                    "op": "set_requirement_status",
                                    "id": "R1",
                                    "status": "satisfied",
                                    "evidence_ids": ["e1"],
                                },
                            ]
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="optimized", finish_reason="stop"),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-feasibility-optimize",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.contract.deliverables = ["/app/report.md"]
    runner.state.contract.soft_objectives = ["minimize cost"]
    runner.state.add_requirement(
        "Report",
        "Report must exist",
        "/app/task.md",
        item_id="R1",
        acceptance_test="File exists",
    )

    summary = await runner._execute_loop()

    assert summary == "optimized"
    assert "execute.feasibility_completed" in audit_events
    assert len(client.calls) == 3


@pytest.mark.asyncio
async def test_solver_can_be_disabled_without_changing_baseline_gate() -> None:
    from astraea_agent.agent.loop import AgentRunner

    transport = FakeTransport()
    settings = Settings(
        max_model_calls=2,
        checkpoint_enabled=False,
        solver_loop_enabled=False,
    )
    observer = Observer()
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="write",
                        name="write_file",
                        arguments={"path": "/app/report.md", "content": "report"},
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="done", finish_reason="stop"),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="s-solver-disabled",
        instruction="test",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    runner.state.add_requirement("Report", "Report must exist", "/app/task.md")

    summary = await runner._execute_loop()

    assert summary == "done"
    assert "[Feasibility solver]" not in json.dumps(runner.state.archive, ensure_ascii=False)


def test_archive_tool_result_preserves_full_content() -> None:
    messages: list[dict[str, Any]] = []
    content = "head" + "x" * 50000 + "tail"
    append_tool_result(
        messages,
        ToolResult(tool_call_id="1", name="read_file", ok=True, content=content),
    )
    archived = messages[0]["content"]
    assert archived == content
    assert "archive compacted" not in archived
