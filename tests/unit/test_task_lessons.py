"""任务内 lesson updates through update_task_state."""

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
from astraea_agent.tools.workspace import update_task_state
from tests.fakes import FakeTransport


@pytest.mark.asyncio
async def test_update_task_state_records_lessons() -> None:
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
    _, metadata = await update_task_state(
        {
            "update": {
                "lessons": [
                    {
                        "trigger": "PDF 无文本",
                        "failure": "提取为空",
                        "root_cause": "扫描件",
                        "fix": "使用 OCR",
                        "validation": "页码文本非空",
                        "scope": "current_task",
                    }
                ]
            }
        },
        ctx,
    )
    assert state.lessons[0].id == "l1"
    assert metadata == {"constraints": 0, "deliveries": 0}
    summary = json.loads(state.prompt_summary())
    assert summary["lessons"][0]["fix"] == "使用 OCR"
    assert "使用 OCR" not in state.verification_summary()


@pytest.mark.asyncio
async def test_update_task_state_accepts_stringified_payload() -> None:
    """Some models double-encode the update; accept JSON-string payloads."""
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
    payload = json.dumps(
        {
            "requirements": [
                {
                    "title": "提交报告",
                    "statement": "提交工程报告",
                }
            ],
            "contract": {"deliverables": ["report.md"]},
        }
    )
    content, metadata = await update_task_state({"update": payload}, ctx)
    assert content == "Task state updated"
    assert any(
        req.title == "提交报告" for req in state.requirements.values()
    )
    assert state.contract.deliverables


@pytest.mark.asyncio
async def test_plan_updates_are_task_local() -> None:
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="任务",
        contract=TaskContract(goal="任务"),
    )
    state.apply_update(
        {"plan": [{"id": "s1", "title": "Inspect", "verification": "Read input"}]}
    )
    state.apply_update(
        {
            "plan": [
                {
                    "id": "s1",
                    "title": "Inspect",
                    "status": "done",
                    "verification": "Read input",
                    "note": "Evidence collected",
                }
            ]
        }
    )
    assert len(state.plan) == 1
    assert state.plan[0].status == "done"

    assert "Evidence collected" in json.dumps(state.prompt_summary())
