"""原创性与架构边界测试。"""

from __future__ import annotations

from pathlib import Path


def test_no_ple_implementation_imports() -> None:
    root = Path(__file__).parents[2] / "src"
    forbidden = ("ple.kit", "sample_submissions", "taskbridge")
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for marker in forbidden:
            assert marker not in text, f"发现禁止引用: {path}: {marker}"


def test_no_task_specific_branches() -> None:
    root = Path(__file__).parents[2] / "src"
    task_ids = (
        "data-hall-mep-routing",
        "data-center-site-model",
        "engineers-estimate-check",
        "lv-cable-sizing",
    )
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for task_id in task_ids:
            assert task_id not in text, f"发现任务特定分支: {path}: {task_id}"
