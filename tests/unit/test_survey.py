"""仓库勘察与版本信号测试。"""

from __future__ import annotations

import pytest

from astraea_agent.config import Settings
from astraea_agent.mcp import MCPClient
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolContext
from astraea_agent.tools.survey import classify_file, survey_repository
from tests.fakes import FakeTransport


@pytest.mark.asyncio
async def test_survey_repository_classifies_files_and_versions() -> None:
    transport = FakeTransport()
    observer = Observer()
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="任务",
        contract=TaskContract(goal="任务"),
    )
    ctx = ToolContext(
        transport=transport,
        state=state,
        budget=Budget(600),
        settings=Settings(),
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=600,
        max_output_bytes=100_000,
    )
    summary, metadata = await survey_repository({"max_depth": 4}, ctx)
    assert state.repository["/app/input.txt"].kind == "text"
    assert state.repository["/app/README_REV2.md"].kind == "version_document"
    assert "rev" in state.repository["/app/README_REV2.md"].version_signals
    assert metadata["entries"] == 3
    assert "Version clues" in summary


def test_classify_common_engineering_files() -> None:
    assert classify_file("a.pdf") == "pdf"
    assert classify_file("a.xlsx") == "excel"
    assert classify_file("a.eml") == "email"
    assert classify_file("a.ifc") == "cad_ifc"
    assert classify_file("a.png") == "image"
