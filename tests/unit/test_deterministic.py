"""确定性工程验证测试。"""

from __future__ import annotations

from astraea_agent.state import TaskContract, TaskState
from astraea_agent.verification import DeterministicVerifier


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
