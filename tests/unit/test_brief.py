"""任务 Markdown 投影与清理测试。"""

from __future__ import annotations

from pathlib import Path

from astraea_agent.state import TaskContract, TaskState
from astraea_agent.state.brief import TaskBriefStore
from astraea_agent.state.task_skills import TaskSkillStore


def test_task_brief_store_writes_and_cleans() -> None:
    state = TaskState(
        session="brief-test-session",
        workdir="/app",
        instruction="请生成报告",
        contract=TaskContract(goal="请生成报告"),
    )
    state.add_requirement("报告", "包含计算结果", "/app/task.txt")
    store = TaskBriefStore(state)
    try:
        store.sync()
        skills = TaskSkillStore(store.root)
        assert skills.add_skills(
            [{"title": "Test technique", "technique": "Read bounded ranges."}]
        ) == 1
        root = Path(store.root)
        assert (root / "task_brief.md").is_file()
        assert (root / "requirements.md").is_file()
        assert (root / "standards.md").is_file()
        assert (root / "evidence_index.md").is_file()
        assert (root / "calculation_ledger.md").is_file()
        assert (root / "skill.md").is_file()
        assert not (root / "playbook.md").exists()
        assert "请生成报告" in (root / "task_brief.md").read_text(encoding="utf-8")
    finally:
        store.cleanup()
    assert not store.root.exists()
    assert not store.root.parent.joinpath(store.root.name, "skills").exists()


def test_task_brief_directories_are_unique() -> None:
    stores = [
        TaskBriefStore(
            TaskState(
                session="same-session",
                workdir="/app",
                instruction="任务",
                contract=TaskContract(goal="任务"),
            )
        )
        for _ in range(2)
    ]
    try:
        assert stores[0].root != stores[1].root
    finally:
        for store in stores:
            store.cleanup()
