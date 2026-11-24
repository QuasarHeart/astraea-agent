"""契约与规划门禁测试。"""

from __future__ import annotations

import pytest

from astraea_agent.agent.planning import PlanningAgent
from astraea_agent.config import Settings
from astraea_agent.contracts import ModelTurn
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
    gateway = ModelGateway(
        settings,
        ModelProfile(),
        observer,
        ScriptedModelClient(
            [
                ModelTurn(text="契约已整理", finish_reason="stop"),
                ModelTurn(text="计划已整理", finish_reason="stop"),
            ]
        ),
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

    planner = PlanningAgent(
        state, gateway, build_registry(), context, settings, observer, usage
    )
    await planner.build_contract()
    await planner.build_plan()
    assert state.requirements
    assert state.contract.deliverables
    assert state.plan
    assert all(step.verification for step in state.plan)
