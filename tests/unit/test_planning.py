"""契约与规划门禁测试。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from astraea_agent.agent.planning import PlanningAgent
from astraea_agent.config import Settings
from astraea_agent.contracts import ModelTurn, ToolCall
from astraea_agent.mcp import MCPClient
from astraea_agent.models import ModelGateway, ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolContext
from astraea_agent.tools.catalog import build_registry
from tests.fakes import FakeStream, FakeTransport, ScriptedModelClient, tool_chunk


@pytest.mark.asyncio
async def test_planning_fallback_creates_bounded_contract_and_plan() -> None:
    transport = FakeTransport()
    observer = Observer()
    settings = Settings(
        reasoning_effort="max",
        requirements_reasoning_effort="high",
        planning_reasoning_effort="medium",
    )
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="完成工程报告",
        contract=TaskContract(goal="完成工程报告"),
    )
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="req-state",
                        name="update_task_state",
                        arguments={
                            "update": {
                                "operations": [
                                    {"op": "set_contract", "deliverables": ["report.md"]},
                                    {
                                        "op": "upsert_requirement",
                                        "statement": "提交工程报告",
                                        "source": "task_instruction",
                                        "acceptance": "报告存在且可解析",
                                    },
                                ]
                            }
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="plan-state",
                        name="update_task_state",
                        arguments={
                            "update": {
                                "operations": [
                                    {
                                        "op": "upsert_plan",
                                        "title": "检查输入",
                                        "verification": "记录来源",
                                    }
                                ]
                            }
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
        ]
    )
    gateway = ModelGateway(
        settings, ModelProfile(supports_reasoning_effort=True), observer, client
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
    )

    async def usage(_: ModelTurn) -> None:
        return None

    planner = PlanningAgent(state, gateway, build_registry(), context, settings, observer, usage)
    await planner.build_contract()
    await planner.build_plan()
    assert state.requirements
    assert state.contract.deliverables
    assert state.plan
    assert all(step.verification for step in state.plan)
    assert "task contract" in client.calls[0]["messages"][1]["content"]
    assert "bounded, evidence-led plan" not in client.calls[0]["messages"][1]["content"]
    assert "bounded, evidence-led plan" in client.calls[1]["messages"][1]["content"]
    assert client.calls[0]["reasoning_effort"] == "high"
    assert client.calls[1]["reasoning_effort"] == "medium"
    assert len(client.calls) == 2  # no gate retries needed when state was written
    assert len(state.plan) == 1
    assert state.plan[0].title == "检查输入"
    for call in client.calls:
        tool_names = {item["function"]["name"] for item in call["tools"]}
        assert "read_file" in tool_names
        assert "write_file" not in tool_names
        assert "run_command" not in tool_names
        assert "mcp_search" not in tool_names
        assert "mcp_describe" not in tool_names


@pytest.mark.asyncio
async def test_planning_defers_state_update_until_after_inspection_results() -> None:
    transport = FakeTransport()
    observer = Observer()
    settings = Settings()
    state = TaskState(
        session="s-barrier",
        workdir="/app",
        instruction="完成工程报告",
        contract=TaskContract(goal="完成工程报告"),
    )
    state_call = ToolCall(
        id="state-1",
        name="update_task_state",
        arguments={
            "update": {
                "operations": [
                    {"op": "set_contract", "deliverables": ["report.md"]},
                    {
                        "op": "upsert_requirement",
                        "statement": "提交工程报告",
                        "source": "task_instruction",
                    },
                ]
            }
        },
    )
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(id="read-1", name="read_file", arguments={"path": "/app/input.txt"}),
                    state_call,
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="state-2",
                        name="update_task_state",
                        arguments=state_call.arguments,
                    )
                ],
                finish_reason="tool_calls",
            ),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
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

    async def usage(_: ModelTurn) -> None:
        return None

    planner = PlanningAgent(state, gateway, build_registry(), context, settings, observer, usage)
    await planner.build_contract()
    assert len(client.calls) == 2
    assert len(transport.requests) == 1
    assert state.contract.deliverables == ["report.md"]
    assert any(item.title == "提交工程报告" for item in state.requirements.values())


@pytest.mark.asyncio
async def test_planning_executes_salvaged_prefix_after_stream_cap() -> None:
    transport = FakeTransport()
    observer = Observer()
    settings = Settings(max_stream_tool_calls=20)
    state = TaskState(
        session="s-stream-cap",
        workdir="/app",
        instruction="完成工程报告",
        contract=TaskContract(goal="完成工程报告"),
    )
    read_calls = [
        ToolCall(id=f"read-{index}", name="read_file", arguments={"path": "/app/input.txt"})
        for index in range(21)
    ]
    client = ScriptedModelClient(
        [
            ModelTurn(tool_calls=read_calls, finish_reason="tool_calls"),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="state-after-reads",
                        name="update_task_state",
                        arguments={
                            "update": {
                                "operations": [
                                    {"op": "set_contract", "deliverables": ["report.md"]},
                                    {
                                        "op": "upsert_requirement",
                                        "statement": "提交工程报告",
                                        "source": "task_instruction",
                                    },
                                ]
                            }
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
        ]
    )
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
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

    async def usage(_: ModelTurn) -> None:
        return None

    planner = PlanningAgent(state, gateway, build_registry(), context, settings, observer, usage)
    await planner.build_contract()
    assert len(client.calls) == 2
    assert sum(
        event.name == "tool.started" and event.data.get("tool") == "read_file"
        for event in observer.events()
    ) == 20
    assert state.contract.deliverables == ["report.md"]


@pytest.mark.asyncio
async def test_planning_gate_retries_then_falls_back_when_state_never_written() -> None:
    transport = FakeTransport()
    observer = Observer()
    settings = Settings()
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="完成工程报告",
        contract=TaskContract(goal="完成工程报告"),
    )
    client = ScriptedModelClient(
        [ModelTurn(text="no state written", finish_reason="stop")] * 6
    )
    gateway = ModelGateway(
        settings, ModelProfile(supports_reasoning_effort=True), observer, client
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
    )

    async def usage(_: ModelTurn) -> None:
        return None

    planner = PlanningAgent(state, gateway, build_registry(), context, settings, observer, usage)
    await planner.build_contract()
    await planner.build_plan()
    # Each phase: one initial run + up to two gate retries, then generic fallback.
    assert len(client.calls) == 6
    assert state.requirements
    assert all(
        requirement.title == "Original task objective"
        for requirement in state.requirements.values()
    )
    assert len(state.plan) == 1
    assert state.plan[0].title == "Analyze inputs and produce deliverables"


@pytest.mark.asyncio
async def test_planning_timeout_forces_immediate_state_update() -> None:
    transport = FakeTransport()
    observer = Observer()
    settings = Settings(max_transport_timeouts=2)
    state = TaskState(
        session="s-timeout",
        workdir="/app",
        instruction="完成工程报告",
        contract=TaskContract(goal="完成工程报告"),
    )

    class TimeoutThenStateClient:
        def __init__(self) -> None:
            self.calls: list[dict] = []
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs):
            self.calls.append(kwargs)
            if len(self.calls) == 1:
                raise TimeoutError
            if len(self.calls) == 2:
                return FakeStream(
                    [
                        tool_chunk(
                            "req-state",
                            "update_task_state",
                            {
                                "update": {
                                    "operations": [
                                        {
                                            "op": "upsert_requirement",
                                            "statement": "提交工程报告",
                                            "source": "task",
                                        }
                                    ]
                                }
                            },
                        )
                    ]
                )
            return FakeStream(
                [
                    tool_chunk(
                        "plan-state",
                        "update_task_state",
                        {
                            "update": {
                                "operations": [
                                    {"op": "upsert_plan", "title": "整理报告"}
                                ]
                            }
                        },
                    )
                ]
            )

    client = TimeoutThenStateClient()
    gateway = ModelGateway(
        settings, ModelProfile(supports_reasoning_effort=True), observer, client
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
    )

    async def usage(_: ModelTurn) -> None:
        return None

    planner = PlanningAgent(state, gateway, build_registry(), context, settings, observer, usage)
    await planner.build_contract()
    await planner.build_plan()

    assert state.requirements
    assert state.plan
    assert "tool_choice" not in client.calls[1]
    assert "Planning timeout" in client.calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_planning_repeated_timeouts_fall_back_to_minimum_state() -> None:
    transport = FakeTransport()
    observer = Observer()
    settings = Settings(max_transport_timeouts=2)
    state = TaskState(
        session="s-timeout-fallback",
        workdir="/app",
        instruction="完成工程报告",
        contract=TaskContract(goal="完成工程报告"),
    )

    class TimeoutClient:
        def __init__(self) -> None:
            self.calls = 0
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        async def create(self, **kwargs):
            self.calls += 1
            raise TimeoutError

    client = TimeoutClient()
    gateway = ModelGateway(
        settings, ModelProfile(supports_reasoning_effort=True), observer, client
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
    )

    async def usage(_: ModelTurn) -> None:
        return None

    planner = PlanningAgent(state, gateway, build_registry(), context, settings, observer, usage)
    await planner.build_contract()
    await planner.build_plan()

    assert client.calls == 4
    assert next(iter(state.requirements.values())).title == "Original task objective"
    assert state.plan[0].title == "Analyze inputs and produce deliverables"


@pytest.mark.asyncio
async def test_contract_gate_retry_reuses_previous_tool_history() -> None:
    transport = FakeTransport()
    observer = Observer()
    settings = Settings()
    state = TaskState(
        session="s-history",
        workdir="/app",
        instruction="完成工程报告",
        contract=TaskContract(goal="完成工程报告"),
    )
    client = ScriptedModelClient(
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(id="read-1", name="read_file", arguments={"path": "input.txt"})
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(text="证据已读取，但尚未写状态", finish_reason="stop"),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="req-state",
                        name="update_task_state",
                        arguments={
                            "update": {
                                "operations": [
                                    {
                                        "op": "upsert_requirement",
                                        "statement": "提交工程报告",
                                        "source": "/app/input.txt",
                                    }
                                ]
                            }
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="plan-state",
                        name="update_task_state",
                        arguments={
                            "update": {
                                "operations": [
                                    {
                                        "op": "upsert_plan",
                                        "title": "整理报告",
                                        "verification": "检查报告内容",
                                    }
                                ]
                            }
                        },
                    )
                ],
                finish_reason="tool_calls",
            ),
        ]
    )
    gateway = ModelGateway(
        settings, ModelProfile(supports_reasoning_effort=True), observer, client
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
    )

    async def usage(_: ModelTurn) -> None:
        return None

    planner = PlanningAgent(state, gateway, build_registry(), context, settings, observer, usage)
    await planner.build_contract()
    await planner.build_plan()

    retry_messages = client.calls[2]["messages"]
    serialized = json.dumps(retry_messages, ensure_ascii=False)
    assert "engineering input" in serialized
    assert "read-1" in serialized
    assert "no actual requirements" in retry_messages[-1]["content"]
    assert len(client.calls) == 4
    read_requests = [
        request
        for request in transport.requests
        if request.get("type") == "read_file" and request.get("path") == "/app/input.txt"
    ]
    assert len(read_requests) == 1
