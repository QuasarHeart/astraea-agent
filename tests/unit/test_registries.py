"""需求、标准、仓库与经验登记测试。"""

from __future__ import annotations

import json

from astraea_agent.state import TaskContract, TaskState


def _state() -> TaskState:
    return TaskState(
        session="s",
        workdir="/app",
        instruction="原始任务",
        contract=TaskContract(goal="原始任务"),
    )


def test_apply_update_populates_registries() -> None:
    state = _state()
    state.apply_update(
        {
            "requirements": [
                {
                    "title": "安全",
                    "statement": "所有构件满足承载力要求",
                    "source": "/app/spec.pdf",
                    "revision": "R2",
                    "status": "active",
                    "acceptance_test": "承载力校核通过",
                }
            ],
            "standards": [
                {
                    "code": "GB 50017",
                    "title": "钢结构设计标准",
                    "edition": "2017",
                    "clause": "5.1",
                    "source": "/app/spec.pdf",
                }
            ],
            "lessons": [
                {
                    "trigger": "PDF 文本为空",
                    "failure": "直接提取失败",
                    "root_cause": "扫描件",
                    "fix": "使用 OCR",
                    "validation": "提取到页码文本",
                    "scope": "current_task",
                }
            ],
        }
    )
    assert len(state.requirements) == 1
    assert len(state.standards) == 1
    assert len(state.lessons) == 1
    summary = json.loads(state.prompt_summary())
    assert summary["requirements"][0]["revision"] == "R2"
    assert summary["standards"][0]["code"] == "GB 50017"


def test_calculation_ledger_preserves_units_and_sources() -> None:
    state = _state()
    state.add_calculation(
        title="轴力",
        value=45,
        unit="kN",
        dimension=[1, 1, -2, 0, 0, 0, 0],
        formula="F = gamma * G",
        source_refs=["/app/loads.xlsx:B2"],
        symbol="F",
        status="verified",
    )
    summary = state.verification_summary()
    assert "45" in summary
    assert "kN" in summary
    assert "/app/loads.xlsx:B2" in summary


def test_upsert_replaces_failed_calculation_and_supersedes_requirement() -> None:
    state = _state()
    old_requirement = state.add_requirement("旧需求", "旧内容", "/app/spec.md")
    state.add_calculation(
        title="轴力",
        value=10,
        unit="m",
        dimension=[1, 1, -2, 0, 0, 0, 0],
        formula="F = input",
        symbol="F",
        status="failed",
    )
    state.apply_update(
        {
            "requirements": [
                {
                    "title": "新需求",
                    "statement": "新内容",
                    "source": "/app/spec.md",
                    "supersedes": old_requirement.id,
                    "status": "active",
                }
            ],
            "calculations": [
                {
                    "title": "轴力",
                    "value": 45,
                    "unit": "kN",
                    "dimension": [1, 1, -2, 0, 0, 0, 0],
                    "formula": "F = gamma * G",
                    "symbol": "F",
                    "status": "verified",
                    "source_refs": ["/app/loads.xlsx:B2"],
                }
            ],
        }
    )
    assert old_requirement.status == "superseded"
    assert len(state.calculations) == 1
    calculation = next(iter(state.calculations.values()))
    assert calculation.quantity.value == 45
    assert calculation.quantity.unit == "kN"
    assert calculation.status == "verified"


def test_delete_registry_entries() -> None:
    state = _state()
    requirement = state.add_requirement("需求", "内容", "/app/spec.md")
    state.apply_update({"delete_requirements": [requirement.id]})
    assert not state.requirements


def test_new_ids_do_not_overwrite_after_delete() -> None:
    state = _state()
    first = state.add_requirement("甲", "甲", "src")
    second = state.add_requirement("乙", "乙", "src")
    state.apply_update({"delete_requirements": [first.id]})
    third = state.add_requirement("丙", "丙", "src")
    assert second.id in state.requirements
    assert state.requirements[second.id].title == "乙"
    assert third.id != second.id

    standard_first = state.add_standard("A", "A", "1", "1", "src")
    standard_second = state.add_standard("B", "B", "1", "1", "src")
    state.apply_update({"delete_standards": [standard_first.id]})
    state.add_standard("C", "C", "1", "1", "src")
    assert state.standards[standard_second.id].code == "B"

    state.add_calculation("甲", 1, "m", [1, 0, 0, 0, 0, 0, 0], "x")
    calculation_second = state.add_calculation(
        "乙", 2, "m", [1, 0, 0, 0, 0, 0, 0], "x"
    )
    first_calculation = next(
        item for item in state.calculations.values() if item.title == "甲"
    )
    state.apply_update({"delete_calculations": [first_calculation.id]})
    state.add_calculation("丙", 3, "m", [1, 0, 0, 0, 0, 0, 0], "x")
    assert state.calculations[calculation_second.id].title == "乙"


def test_verification_summary_excludes_parent_decisions_and_lessons() -> None:
    state = _state()
    state.decisions.append("父 Agent 的决策")
    state.add_lesson("触发", "失败", "原因", "修复", "验证", "当前任务")
    state.add_requirement("标题", "要求", "/app/spec.md")
    state.add_standard("CODE", "标准", "2024", "1.0", "/app/spec.md")
    summary = state.verification_summary()
    assert "父 Agent 的决策" not in summary
    assert "触发" not in summary
    assert "要求" in summary
    assert "CODE" in summary
