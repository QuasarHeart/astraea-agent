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
    content, metadata = await update_task_state(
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
    assert metadata["counts"]["lessons"] == 1
    assert metadata["accepted_records"] == 1
    assert content.startswith("Task state updated")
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
    assert "requirements: 1 accepted" in content
    assert metadata["added"]["requirements"] == 1
    assert any(req.title == "提交报告" for req in state.requirements.values())
    assert state.contract.deliverables


@pytest.mark.asyncio
async def test_update_task_state_normalizes_model_field_aliases() -> None:
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="Design",
        contract=TaskContract(goal="Design"),
    )
    report = state.apply_update(
        {
            "contract": {
                "requirements": [
                    {
                        "id": "REQ-1",
                        "text": "Keep the road outside the wetland buffer",
                        "source": "agent_view.json",
                        "revision": "v1.3",
                        "status": "binding",
                        "acceptance": "distance check passes",
                    }
                ],
                "outputs": ["submission/model.ifc"],
                "acceptance": ["IFC4 parse succeeds"],
            },
            "milestones": [
                {
                    "id": "M1",
                    "milestone": "Build IFC baseline",
                    "evidence": "ifcopenshell parses file",
                }
            ],
            "evidence": [{"path": "agent_view.json", "text": "site dimensions"}],
        }
    )
    requirement = state.requirements["REQ-1"]
    assert requirement.statement == "Keep the road outside the wetland buffer"
    assert requirement.status == "active"
    assert requirement.acceptance_test == "distance check passes"
    assert state.contract.deliverables == ["submission/model.ifc"]
    assert state.contract.acceptance_criteria == ["IFC4 parse succeeds"]
    assert state.plan[0].title == "Build IFC baseline"
    assert state.plan[0].verification == "ifcopenshell parses file"
    assert len(state.evidence) == 1
    assert report["normalized"]["requirements"]["accepted"] == 1
    assert report["accepted_records"] == 3


@pytest.mark.asyncio
async def test_update_task_state_reports_ignored_records_instead_of_false_success() -> None:
    transport = FakeTransport()
    observer = Observer()
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="Task",
        contract=TaskContract(goal="Task"),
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
    content, metadata = await update_task_state(
        {
            "update": {
                "requirements": [{"id": "bad-1", "acceptance": "exists"}],
                "plan": [{"id": "no-title"}],
            }
        },
        ctx,
    )
    assert content.startswith("Task state unchanged")
    assert "requirements=1" in content and "plan=1" in content
    assert metadata["accepted_records"] == 0
    assert metadata["normalized"]["requirements"]["ignored"] == 1
    assert metadata["normalized"]["plan"]["ignored"] == 1
    assert not state.requirements
    assert not state.plan


@pytest.mark.asyncio
async def test_plan_updates_are_task_local() -> None:
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="任务",
        contract=TaskContract(goal="任务"),
    )
    state.apply_update({"plan": [{"id": "s1", "title": "Inspect", "verification": "Read input"}]})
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
