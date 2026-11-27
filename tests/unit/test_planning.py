"""契约与规划门禁测试。"""

from __future__ import annotations

import json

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
from tests.fakes import FakeTransport, ScriptedModelClient


@pytest.mark.asyncio
async def test_planning_fallback_creates_bounded_contract_and_plan() -> None:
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
        [
            ModelTurn(
                tool_calls=[
                    ToolCall(
                        id="req-state",
                        name="update_task_state",
                        arguments={
                            "update": {
                                "requirements": [
                                    {
                                        "title": "提交报告",
                                        "statement": "提交工程报告",
                                        "source": "task_instruction",
                                    }
                                ],
                                "contract": {"deliverables": ["report.md"]},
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
                                "plan": [
                                    {"title": "检查输入", "verification": "记录来源"}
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
    await planner.build_plan()
    assert state.requirements
    assert state.contract.deliverables
    assert state.plan
    assert all(step.verification for step in state.plan)
    assert "task contract" in client.calls[0]["messages"][1]["content"]
    assert "bounded, evidence-led plan" not in client.calls[0]["messages"][1]["content"]
    assert "bounded, evidence-led plan" in client.calls[1]["messages"][1]["content"]
    assert len(client.calls) == 2  # no gate retries needed when state was written
    assert len(state.plan) == 1
    assert state.plan[0].title == "检查输入"
    for call in client.calls:
        tool_names = {item["function"]["name"] for item in call["tools"]}
        assert "read_file" in tool_names
        assert "write_file" not in tool_names
        assert "run_command" not in tool_names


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
                                "requirements": [
                                    {
                                        "title": "报告要求",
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
                                "plan": [
                                    {"title": "整理报告", "verification": "检查报告内容"}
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
