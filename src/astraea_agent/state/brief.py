"""Task-level Markdown projection and temp-dir management."""

from __future__ import annotations

import re
import tempfile
from pathlib import Path

from .task import TaskState


def _safe_session(session: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", session).strip("._")
    return safe or "session"


def _fenced(text: str) -> str:
    longest = max((len(match) for match in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def _cell(value: object) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


class TaskBriefStore:
    """Write only to the serve container temp dir, never the task workspace or artifacts."""

    def __init__(self, state: TaskState) -> None:
        self.state = state
        parent = Path("/tmp/astraea")
        parent.mkdir(parents=True, exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix=f"{_safe_session(state.session)}-", dir=parent))
        self._write("task_brief.md", self._task_brief())
        self.sync_skill()
        state.brief_path = str(self.root / "task_brief.md")

    def _write(self, name: str, content: str) -> None:
        target = self.root / name
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(content, encoding="utf-8")
        temporary.replace(target)

    def _task_brief(self) -> str:
        return (
            "# Task Brief\n\n"
            f"- session: `{self.state.session}`\n"
            f"- workdir: `{self.state.workdir}`\n"
            f"- created_at: `{self.state.created_at}`\n\n"
            "## Original Instruction\n\n"
            f"{_fenced(self.state.instruction)}\n"
        )

    def _task_skill(self) -> str:
        lines = [
            "# Task-local Progress and Lessons",
            "",
            "> This file belongs only to the current task; it is not a reusable global skill.",
            "",
            f"- Current phase: `{self.state.current_phase}`",
            "- Phase status: "
            + (
                ", ".join(
                    f"{phase}={status}" for phase, status in self.state.phase_status.items()
                )
                or "not recorded"
            ),
            "",
            "## Current plan",
            "",
        ]
        if self.state.plan:
            lines.extend(
                f"- [{step.status}] {step.id}: {step.title} — verify: {step.verification}"
                + (f"; note: {step.note}" if step.note else "")
                for step in self.state.plan[-24:]
            )
        else:
            lines.append("- No plan recorded yet.")
        lines.extend(["", "## Recent task-local lessons", ""])
        if self.state.lessons:
            for lesson in self.state.lessons[-12:]:
                lines.extend(
                    [
                        f"### {lesson.id}: {lesson.trigger or 'Observed pitfall'}",
                        f"- Failure: {lesson.failure or 'Not specified'}",
                        f"- Root cause: {lesson.root_cause or 'Not specified'}",
                        f"- Fix: {lesson.fix}",
                        f"- Validation: {lesson.validation or 'Not yet specified'}",
                        f"- Scope/confidence: {lesson.scope} / {lesson.confidence}",
                        "",
                    ]
                )
        else:
            lines.append("- No lessons recorded yet.")
        return "\n".join(lines).rstrip() + "\n"

    def sync_skill(self) -> None:
        self._write("skill.md", self._task_skill())

    def sync(self) -> None:
        self._write("task_brief.md", self._task_brief())
        self.sync_skill()
        requirements = [
            "# Requirements\n\n",
            "| ID | Title | Statement | Source | Revision | Status | Hard | Acceptance |\n",
            "|---|---|---|---|---|---|---|---|\n",
        ]
        for requirement in self.state.requirements.values():
            requirements.append(
                "| "
                + " | ".join(
                    _cell(value)
                    for value in (
                        requirement.id,
                        requirement.title,
                        requirement.statement,
                        requirement.source,
                        requirement.revision,
                        requirement.status,
                        requirement.hard_constraint,
                        requirement.acceptance_test,
                    )
                )
                + " |\n"
            )
        self._write("requirements.md", "".join(requirements))

        standards = [
            "# Standards\n\n",
            "| ID | Code | Title | Edition | Clause | Source | Applicability | Status |\n",
            "|---|---|---|---|---|---|---|---|\n",
        ]
        for standard in self.state.standards.values():
            standards.append(
                "| "
                + " | ".join(
                    _cell(value)
                    for value in (
                        standard.id,
                        standard.code,
                        standard.title,
                        standard.edition,
                        standard.clause,
                        standard.source,
                        standard.applicability,
                        standard.status,
                    )
                )
                + " |\n"
            )
        self._write("standards.md", "".join(standards))

        evidence = [
            "# Evidence Index\n\n",
            "| ID | Kind | Source | Summary | SHA256 |\n",
            "|---|---|---|---|---|\n",
        ]
        for evidence_item in self.state.evidence.values():
            evidence.append(
                "| "
                + " | ".join(
                    _cell(value)
                    for value in (
                        evidence_item.id,
                        evidence_item.kind,
                        evidence_item.source,
                        evidence_item.summary,
                        evidence_item.sha256,
                    )
                )
                + " |\n"
            )
        self._write("evidence_index.md", "".join(evidence))

        calculations = [
            "# Calculation Ledger\n\n",
            "| ID | Title | Value | Unit | Dimension | Formula | Sources | Status |\n",
            "|---|---|---|---|---|---|---|---|\n",
        ]
        for calculation in self.state.calculations.values():
            calculations.append(
                "| "
                + " | ".join(
                    _cell(value)
                    for value in (
                        calculation.id,
                        calculation.title,
                        calculation.quantity.value,
                        calculation.quantity.unit,
                        calculation.quantity.dimension,
                        calculation.formula,
                        calculation.source_refs,
                        calculation.status,
                    )
                )
                + " |\n"
            )
        self._write("calculation_ledger.md", "".join(calculations))

        playbook = ["# Task Playbook\n\n"]
        for lesson in self.state.lessons:
            playbook.extend(
                [
                    f"## {lesson.id}: {lesson.trigger}\n\n",
                    f"- failure: {lesson.failure}\n",
                    f"- root_cause: {lesson.root_cause}\n",
                    f"- fix: {lesson.fix}\n",
                    f"- validation: {lesson.validation}\n",
                    f"- scope: {lesson.scope}\n",
                    f"- confidence: {lesson.confidence}\n\n",
                ]
            )
        self._write("playbook.md", "".join(playbook))

    def cleanup(self) -> None:
        for path in self.root.glob("*"):
            if path.is_file():
                path.unlink(missing_ok=True)
        try:
            self.root.rmdir()
        except OSError:
            pass
