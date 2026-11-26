"""契约与规划门禁测试。"""

from __future__ import annotations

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
            ModelTurn(text="契约已整理", finish_reason="stop"),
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
            ModelTurn(text="计划已整理", finish_reason="stop"),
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
    assert len(state.plan) == 1
    assert state.plan[0].title == "检查输入"
    for call in client.calls:
        tool_names = {item["function"]["name"] for item in call["tools"]}
        assert "read_file" in tool_names
        assert "write_file" not in tool_names
        assert "run_command" not in tool_names
