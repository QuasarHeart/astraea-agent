"""任务内经验工具测试。"""

from __future__ import annotations

import json

import pytest

from astraea_agent.config import Settings
from astraea_agent.mcp import MCPClient
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolContext
from astraea_agent.tools.playbook import record_lesson
from tests.fakes import FakeTransport


@pytest.mark.asyncio
async def test_record_lesson_is_injected_into_task_summary() -> None:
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
    _, metadata = await record_lesson(
        {
            "trigger": "PDF 无文本",
            "failure": "提取为空",
            "root_cause": "扫描件",
            "fix": "使用 OCR",
            "validation": "页码文本非空",
            "scope": "current_task",
        },
        ctx,
    )
    assert metadata["lesson_id"] == "l1"
    summary = json.loads(state.prompt_summary())
    assert summary["lessons"][0]["fix"] == "使用 OCR"
    assert "使用 OCR" not in state.verification_summary()
