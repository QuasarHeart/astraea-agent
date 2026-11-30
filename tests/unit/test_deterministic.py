"""确定性工程验证测试。"""

from __future__ import annotations

import pytest

from astraea_agent.config import Settings
from astraea_agent.mcp import MCPClient
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget, WorkspaceSnapshot
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolContext
from astraea_agent.verification import ContainerDeterministicGate, DeterministicVerifier
from tests.fakes import FakeTransport


def _state() -> TaskState:
    return TaskState(
        session="s",
        workdir="/app",
        instruction="任务",
        contract=TaskContract(goal="任务"),
    )


def test_detects_missing_delivery_and_unknown_unit() -> None:
    state = _state()
    state.mark_delivery("/app/report.md", status="missing")
    state.add_calculation(
        title="长度",
        value=12,
        unit="furlong",
        dimension=[1, 0, 0, 0, 0, 0, 0],
        formula="L = input",
    )
    codes = {issue.code for issue in DeterministicVerifier().run(state)}
    assert "delivery_missing" in codes
    assert "unknown_unit" in codes
    assert "missing_source" in codes


def test_detects_dimension_mismatch_and_incomplete_standard() -> None:
    state = _state()
    state.add_calculation(
        title="力",
        value=10,
        unit="m",
        dimension=[1, 1, -2, 0, 0, 0, 0],
        formula="F = input",
        source_refs=["/app/input.txt"],
    )
    state.add_standard("CODE", "标准", "", "", "")
    codes = {issue.code for issue in DeterministicVerifier().run(state)}
    assert "dimension_mismatch" in codes
    assert "incomplete_standard" in codes


def test_required_file_delivery_is_error_when_missing() -> None:
    state = _state()
    state.contract.deliverables = ["/app/report.md"]
    issues = DeterministicVerifier().run(state)
    issue = next(item for item in issues if item.code == "no_deliveries")
    assert issue.severity == "error"


def test_clean_state_has_no_errors() -> None:
    state = _state()
    state.mark_delivery("/app/report.md", status="verified")
    state.add_requirement(
        "报告",
        "包含结果",
        "/app/task.txt",
        status="active",
        acceptance_test="文件存在",
    )
    issues = DeterministicVerifier().run(state)
    assert not [issue for issue in issues if issue.severity == "error"]


def test_supporting_files_do_not_create_hard_delivery_errors() -> None:
    state = _state()
    state.contract.deliverables = ["/app/report.md"]
    state.mark_delivery("/app/report.md", status="verified")
    state.mark_delivery("/app/scripts/helper.py", status="missing", graded=False)
    issues = DeterministicVerifier().run(state)
    assert not [issue for issue in issues if issue.severity == "error"]


@pytest.mark.asyncio
async def test_container_gate_normalizes_relative_deliverables() -> None:
    state = _state()
    state.contract.deliverables = ["submission/model.ifc"]
    state.mark_delivery("submission/model.ifc", status="verified")
    transport = FakeTransport()
    observer = Observer()
    context = ToolContext(
        transport=transport,
        state=state,
        budget=Budget(60),
        settings=Settings(),
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=60,
        max_output_bytes=10000,
    )

    await ContainerDeterministicGate(observer).check(state, context)

    command = transport.requests[-1]["command"]
    assert "/app/submission/model.ifc" in command
    assert "deliverables = ['/app/submission/model.ifc']" in command
    assert "ifcopenshell.validate" in command
    assert "gate_ifc_schema" in command
    assert "gate_ifc_schema_warning" in command
    assert "IfcGloballyUniqueId" in command


@pytest.mark.asyncio
async def test_container_gate_uses_unclassified_contract_alias() -> None:
    state = _state()
    state.contract.deliverables = ["submission/model.ifc"]
    resolved = "/app/files/task/submission/model.ifc"
    state.mark_delivery(resolved, status="written", graded=False)
    snapshot = WorkspaceSnapshot(
        workdir="/app",
        real_workdir="/app",
        tree_lines=[f"{resolved}\t10", "/app/files/task/Task.md\t10"],
    )
    transport = FakeTransport()
    observer = Observer()
    context = ToolContext(
        transport=transport,
        state=state,
        budget=Budget(60),
        settings=Settings(),
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=60,
        max_output_bytes=10000,
    )

    await ContainerDeterministicGate(observer).check(state, context, snapshot)

    command = transport.requests[-1]["command"]
    assert f"deliverables = ['{resolved}']" in command
    assert "/app/submission/model.ifc" not in command


@pytest.mark.asyncio
async def test_container_gate_failure_is_an_error() -> None:
    class FailedGateTransport(FakeTransport):
        async def request(self, payload: dict, timeout_sec: float | None = None) -> dict:
            if payload.get("type") == "exec":
                return {"exit_code": 1, "output": "gate crashed", "timed_out": False}
            return await super().request(payload, timeout_sec)

    state = _state()
    state.contract.deliverables = ["/app/report.md"]
    transport = FailedGateTransport()
    observer = Observer()
    context = ToolContext(
        transport=transport,
        state=state,
        budget=Budget(60),
        settings=Settings(),
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=60,
        max_output_bytes=10000,
    )

    issues = await ContainerDeterministicGate(observer).check(state, context)

    assert any(
        issue.code == "container_gate_failed" and issue.severity == "error"
        for issue in issues
    )


@pytest.mark.asyncio
async def test_container_gate_uses_resolved_contract_alias() -> None:
    state = _state()
    state.contract.deliverables = ["submission/model.ifc"]
    resolved = "/app/files/task/submission/model.ifc"
    state.mark_delivery(resolved, status="verified", graded=True)
    snapshot = WorkspaceSnapshot(
        workdir="/app",
        real_workdir="/app",
        tree_lines=[f"{resolved}\t10", "/app/files/task/Task.md\t10"],
    )
    transport = FakeTransport()
    observer = Observer()
    context = ToolContext(
        transport=transport,
        state=state,
        budget=Budget(60),
        settings=Settings(),
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=60,
        max_output_bytes=10000,
    )

    await ContainerDeterministicGate(observer).check(state, context, snapshot)

    command = transport.requests[-1]["command"]
    assert f"deliverables = ['{resolved}']" in command
    assert "/app/submission/model.ifc" not in command
