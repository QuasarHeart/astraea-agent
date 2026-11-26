"""Task contract, constraints, evidence, plan, and delivery list."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from ..contracts import Quantity, TaskEnvelope
from .registries import (
    Calculation,
    Confidence,
    Lesson,
    RepositoryEntry,
    Requirement,
    RequirementStatus,
    StandardReference,
)

ConstraintStatus = Literal["unknown", "satisfied", "violated", "inferred"]
EvidenceKind = Literal["instruction", "file", "derived", "model_assertion"]
StepStatus = Literal["pending", "running", "done", "failed", "skipped"]


def _next_id(prefix: str, registry: dict[str, Any]) -> str:
    index = 1
    while f"{prefix}{index}" in registry:
        index += 1
    return f"{prefix}{index}"


@dataclass(slots=True)
class TaskContract:
    goal: str
    deliverables: list[str] = field(default_factory=list)
    hard_constraints: list[str] = field(default_factory=list)
    soft_objectives: list[str] = field(default_factory=list)
    assumptions: list[str] = field(default_factory=list)
    acceptance_criteria: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Constraint:
    id: str
    text: str
    source: str = "instruction"
    status: ConstraintStatus = "unknown"
    evidence_ids: list[str] = field(default_factory=list)
    note: str = ""


@dataclass(slots=True)
class Evidence:
    id: str
    kind: EvidenceKind
    source: str
    summary: str
    sha256: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class PlanStep:
    id: str
    title: str
    verification: str
    status: StepStatus = "pending"
    note: str = ""


@dataclass(slots=True)
class DeliveryItem:
    path: str
    status: Literal["written", "packaged", "verified", "missing", "invalid"] = "written"
    size: int | None = None
    sha256: str = ""
    note: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TaskState:
    session: str
    workdir: str
    instruction: str
    contract: TaskContract
    requirements: dict[str, Requirement] = field(default_factory=dict)
    standards: dict[str, StandardReference] = field(default_factory=dict)
    repository: dict[str, RepositoryEntry] = field(default_factory=dict)
    lessons: list[Lesson] = field(default_factory=list)
    calculations: dict[str, Calculation] = field(default_factory=dict)
    brief_path: str = ""
    constraints: dict[str, Constraint] = field(default_factory=dict)
    evidence: dict[str, Evidence] = field(default_factory=dict)
    plan: list[PlanStep] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    deliveries: dict[str, DeliveryItem] = field(default_factory=dict)
    archive: list[dict[str, Any]] = field(default_factory=list)
    final_summary: str = ""
    verifier_summary: str = ""
    current_phase: str = "received"
    phase_status: dict[str, str] = field(default_factory=dict)
    context_generation: int = 0
    created_at: float = field(default_factory=time.time)

    @classmethod
    def from_envelope(cls, envelope: TaskEnvelope) -> TaskState:
        state = cls(
            session=envelope.session,
            workdir=envelope.workdir,
            instruction=envelope.instruction,
            contract=TaskContract(goal=envelope.instruction),
        )
        state.archive.append({"role": "user", "content": envelope.instruction})
        return state

    def add_constraint(
        self,
        text: str,
        source: str = "instruction",
        status: ConstraintStatus = "unknown",
        note: str = "",
    ) -> Constraint:
        constraint = Constraint(
            id=f"c{len(self.constraints) + 1}",
            text=text,
            source=source,
            status=status,
            note=note,
        )
        self.constraints[constraint.id] = constraint
        return constraint

    def add_evidence(
        self,
        kind: EvidenceKind,
        source: str,
        summary: str,
        content: str | bytes | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Evidence:
        if isinstance(content, str):
            content = content.encode("utf-8")
        digest = hashlib.sha256(content).hexdigest() if content is not None else ""
        item = Evidence(
            id=f"e{len(self.evidence) + 1}",
            kind=kind,
            source=source,
            summary=summary[:4000],
            sha256=digest,
            metadata=metadata or {},
        )
        self.evidence[item.id] = item
        return item

    def mark_delivery(
        self,
        path: str,
        status: Literal["written", "packaged", "verified", "missing", "invalid"] = "written",
        size: int | None = None,
        sha256: str = "",
        note: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> DeliveryItem:
        item = DeliveryItem(
            path=path,
            status=status,
            size=size,
            sha256=sha256,
            note=note,
            metadata=metadata or {},
        )
        self.deliveries[path] = item
        return item

    def add_requirement(
        self,
        title: str,
        statement: str,
        source: str,
        revision: str = "",
        status: str = "unknown",
        supersedes: str = "",
        hard_constraint: bool = True,
        acceptance_test: str = "",
        confidence: str = "explicit",
        item_id: str | None = None,
        replace: bool = False,
    ) -> Requirement:
        if status not in {"active", "draft", "superseded", "rejected", "unknown"}:
            status = "unknown"
        if confidence not in {"explicit", "inferred", "unknown"}:
            confidence = "unknown"
        if supersedes:
            target = self.requirements.get(supersedes)
            if target is None:
                target = next(
                    (value for value in self.requirements.values() if value.title == supersedes),
                    None,
                )
            if target is not None:
                target.status = "superseded"
        if replace and item_id in self.requirements:
            item = self.requirements[item_id]
            item.title = title
            item.statement = statement
            item.source = source
            item.revision = revision
            item.status = cast(RequirementStatus, status)
            item.supersedes = supersedes
            item.hard_constraint = hard_constraint
            item.acceptance_test = acceptance_test
            item.confidence = cast(Confidence, confidence)
            return item
        item = Requirement(
            id=item_id or _next_id("r", self.requirements),
            title=title,
            statement=statement,
            source=source,
            revision=revision,
            status=cast(RequirementStatus, status),
            supersedes=supersedes,
            hard_constraint=hard_constraint,
            acceptance_test=acceptance_test,
            confidence=cast(Confidence, confidence),
        )
        self.requirements[item.id] = item
        return item

    def add_standard(
        self,
        code: str,
        title: str,
        edition: str,
        clause: str,
        source: str,
        applicability: str = "",
        status: str = "unknown",
        item_id: str | None = None,
        replace: bool = False,
    ) -> StandardReference:
        if status not in {"active", "draft", "superseded", "rejected", "unknown"}:
            status = "unknown"
        if replace and item_id in self.standards:
            item = self.standards[item_id]
            item.title = title
            item.edition = edition
            item.clause = clause
            item.source = source
            item.applicability = applicability
            item.status = cast(RequirementStatus, status)
            return item
        item = StandardReference(
            id=item_id or _next_id("std", self.standards),
            code=code,
            title=title,
            edition=edition,
            clause=clause,
            source=source,
            applicability=applicability,
            status=cast(RequirementStatus, status),
        )
        self.standards[item.id] = item
        return item

    def add_calculation(
        self,
        title: str,
        value: float,
        unit: str,
        dimension: list[int],
        formula: str,
        source_refs: list[str] | None = None,
        symbol: str | None = None,
        status: str = "unknown",
        item_id: str | None = None,
        replace: bool = False,
    ) -> Calculation:
        if status not in {"pending", "verified", "failed", "unknown"}:
            status = "unknown"
        quantity = Quantity(
            symbol=symbol,
            value=value,
            unit=unit,
            dimension=dimension,
            source=", ".join(source_refs or []),
            confidence="explicit",
        )
        if replace and item_id in self.calculations:
            item = self.calculations[item_id]
            item.title = title
            item.quantity = quantity
            item.formula = formula
            item.inputs = list(source_refs or [])
            item.source_refs = list(source_refs or [])
            item.status = cast(Literal["pending", "verified", "failed", "unknown"], status)
            item.note = ""
            return item
        item = Calculation(
            id=item_id or _next_id("calc", self.calculations),
            title=title,
            quantity=quantity,
            formula=formula,
            inputs=list(source_refs or []),
            source_refs=list(source_refs or []),
            status=cast(Literal["pending", "verified", "failed", "unknown"], status),
        )
        self.calculations[item.id] = item
        return item

    def add_lesson(
        self,
        trigger: str,
        failure: str,
        root_cause: str,
        fix: str,
        validation: str,
        scope: str,
        confidence: str = "inferred",
    ) -> Lesson:
        if confidence not in {"explicit", "inferred", "unknown"}:
            confidence = "unknown"
        item = Lesson(
            id=f"l{len(self.lessons) + 1}",
            trigger=trigger,
            failure=failure,
            root_cause=root_cause,
            fix=fix,
            validation=validation,
            scope=scope,
            confidence=cast(Confidence, confidence),
        )
        self.lessons.append(item)
        return item

    def apply_update(self, update: dict[str, Any]) -> None:
        """Apply structured updates submitted by the model via update_task_state."""

        contract = update.get("contract")
        if isinstance(contract, dict):
            for name in (
                "deliverables",
                "hard_constraints",
                "soft_objectives",
                "assumptions",
                "acceptance_criteria",
            ):
                values = contract.get(name)
                if isinstance(values, list):
                    setattr(self.contract, name, [str(value) for value in values])

        constraints = update.get("constraints")
        if isinstance(constraints, list):
            for item in constraints:
                if not isinstance(item, dict) or not item.get("text"):
                    continue
                source = str(item.get("source", "model_assertion"))
                status = item.get("status", "unknown")
                if status not in {"unknown", "satisfied", "violated", "inferred"}:
                    status = "unknown"
                self.add_constraint(str(item["text"]), source, status, str(item.get("note", "")))

        evidence = update.get("evidence")
        if isinstance(evidence, list):
            for item in evidence:
                if not isinstance(item, dict) or not item.get("summary"):
                    continue
                kind = item.get("kind", "derived")
                if kind not in {"instruction", "file", "derived", "model_assertion"}:
                    kind = "derived"
                self.add_evidence(kind, str(item.get("source", "model")), str(item["summary"]))

        plan = update.get("plan")
        if isinstance(plan, list):
            for item in plan:
                if not isinstance(item, dict) or not item.get("title"):
                    continue
                title = str(item["title"])
                requested_id = str(item.get("id", ""))
                existing = next(
                    (
                        step
                        for step in self.plan
                        if (requested_id and step.id == requested_id)
                        or step.title.casefold() == title.casefold()
                    ),
                    None,
                )
                status = item.get("status", existing.status if existing else "pending")
                if status not in {"pending", "running", "done", "failed", "skipped"}:
                    status = "pending"
                if existing is not None:
                    existing.verification = str(
                        item.get("verification", existing.verification or "Check output files")
                    )
                    existing.status = cast(StepStatus, status)
                    if item.get("note"):
                        existing.note = str(item["note"])
                else:
                    self.plan.append(
                        PlanStep(
                            id=str(item.get("id") or f"s{len(self.plan) + 1}"),
                            title=title,
                            verification=str(item.get("verification", "Check output files")),
                            status=cast(StepStatus, status),
                            note=str(item.get("note", "")),
                        )
                    )

        decisions = update.get("decisions")
        if isinstance(decisions, list):
            for decision in decisions:
                if decision:
                    self.decisions.append(str(decision))

        deliverables = update.get("deliverables")
        if isinstance(deliverables, list):
            for item in deliverables:
                if not isinstance(item, dict) or not item.get("path"):
                    continue
                self.mark_delivery(str(item["path"]), note=str(item.get("note", "")))

        for delete_key, target in (
            ("delete_requirements", self.requirements),
            ("delete_standards", self.standards),
            ("delete_calculations", self.calculations),
        ):
            delete_ids = update.get(delete_key)
            if isinstance(delete_ids, list):
                for item_id in delete_ids:
                    target.pop(str(item_id), None)

        requirements = update.get("requirements")
        if isinstance(requirements, list):
            for item in requirements:
                if not isinstance(item, dict) or not item.get("statement"):
                    continue
                title = str(item.get("title", item["statement"]))
                requested_id = str(item["id"]) if item.get("id") else None
                existing_id = requested_id if requested_id in self.requirements else None
                if existing_id is None:
                    existing_id = next(
                        (key for key, value in self.requirements.items() if value.title == title),
                        None,
                    )
                self.add_requirement(
                    title=title,
                    statement=str(item["statement"]),
                    source=str(item.get("source", "model")),
                    revision=str(item.get("revision", "")),
                    status=str(item.get("status", "unknown")),
                    supersedes=str(item.get("supersedes", "")),
                    hard_constraint=bool(item.get("hard_constraint", True)),
                    acceptance_test=str(item.get("acceptance_test", "")),
                    confidence=str(item.get("confidence", "explicit")),
                    item_id=existing_id,
                    replace=existing_id is not None,
                )

        standards = update.get("standards")
        if isinstance(standards, list):
            for item in standards:
                if not isinstance(item, dict) or not item.get("code"):
                    continue
                code = str(item["code"])
                requested_id = str(item["id"]) if item.get("id") else None
                existing_id = requested_id if requested_id in self.standards else None
                if existing_id is None:
                    existing_id = next(
                        (key for key, value in self.standards.items() if value.code == code),
                        None,
                    )
                self.add_standard(
                    code=code,
                    title=str(item.get("title", "")),
                    edition=str(item.get("edition", "")),
                    clause=str(item.get("clause", "")),
                    source=str(item.get("source", "model")),
                    applicability=str(item.get("applicability", "")),
                    status=str(item.get("status", "unknown")),
                    item_id=existing_id,
                    replace=existing_id is not None,
                )

        calculations = update.get("calculations")
        if isinstance(calculations, list):
            for item in calculations:
                if not isinstance(item, dict) or not item.get("formula"):
                    continue
                try:
                    value = float(item["value"])
                    unit = str(item["unit"])
                    dimension = [int(value) for value in item.get("dimension", [])]
                except (KeyError, TypeError, ValueError):
                    continue
                if len(dimension) != 7:
                    continue
                title = str(item.get("title", "Calculation"))
                symbol = str(item["symbol"]) if item.get("symbol") else None
                requested_id = str(item["id"]) if item.get("id") else None
                existing_id = requested_id if requested_id in self.calculations else None
                if existing_id is None and symbol:
                    existing_id = next(
                        (
                            key
                            for key, value in self.calculations.items()
                            if value.quantity.symbol == symbol
                        ),
                        None,
                    )
                if existing_id is None and title != "Calculation":
                    existing_id = next(
                        (key for key, value in self.calculations.items() if value.title == title),
                        None,
                    )
                self.add_calculation(
                    title=title,
                    value=value,
                    unit=unit,
                    dimension=dimension,
                    formula=str(item["formula"]),
                    source_refs=[str(ref) for ref in item.get("source_refs", [])],
                    symbol=symbol,
                    status=str(item.get("status", "unknown")),
                    item_id=existing_id,
                    replace=existing_id is not None,
                )

        lessons = update.get("lessons")
        if isinstance(lessons, list):
            for item in lessons:
                if not isinstance(item, dict) or not item.get("fix"):
                    continue
                self.add_lesson(
                    trigger=str(item.get("trigger", "")),
                    failure=str(item.get("failure", "")),
                    root_cause=str(item.get("root_cause", "")),
                    fix=str(item["fix"]),
                    validation=str(item.get("validation", "")),
                    scope=str(item.get("scope", "current_task")),
                    confidence=str(item.get("confidence", "inferred")),
                )

    def prompt_summary(self) -> str:
        # Hard constraints/deliveries/acceptance are never truncated; keep all hard
        # requirements, only the latest 30 soft ones;
        # Soft objectives/assumptions, calculations, evidence, decisions are truncatable.
        _reqs = list(self.requirements.values())
        _hard_ids = {item.id for item in _reqs if item.hard_constraint}
        _recent_ids = {item.id for item in _reqs[-30:]}
        _selected_reqs = [item for item in _reqs if item.id in _hard_ids or item.id in _recent_ids]
        payload = {
            "workflow": {
                "current_phase": self.current_phase,
                "phase_status": dict(self.phase_status),
                "recent_task_notes": self._recent_task_notes(),
            },
            "contract": {
                "deliverables": list(self.contract.deliverables),
                "hard_constraints": list(self.contract.hard_constraints),
                "soft_objectives": self.contract.soft_objectives[-50:],
                "assumptions": self.contract.assumptions[-50:],
                "acceptance_criteria": list(self.contract.acceptance_criteria),
            },
            "requirements": [
                {
                    "id": item.id,
                    "title": item.title,
                    "statement": item.statement,
                    "source": item.source,
                    "revision": item.revision,
                    "status": item.status,
                    "hard_constraint": item.hard_constraint,
                    "acceptance_test": item.acceptance_test,
                }
                for item in _selected_reqs
            ],
            "standards": [
                {
                    "id": item.id,
                    "code": item.code,
                    "edition": item.edition,
                    "clause": item.clause,
                    "source": item.source,
                    "applicability": item.applicability,
                }
                for item in list(self.standards.values())
            ],
            "repository": {
                "entries": len(self.repository),
                "version_candidates": [
                    entry.path for entry in self.repository.values() if entry.version_signals
                ][:50],
            },
            "calculations": [
                {
                    "id": item.id,
                    "title": item.title,
                    "value": item.quantity.value,
                    "unit": item.quantity.unit,
                    "dimension": item.quantity.dimension,
                    "formula": item.formula,
                    "status": item.status,
                    "source_refs": item.source_refs,
                }
                for item in list(self.calculations.values())[-50:]
            ],
            "evidence": [
                {"id": item.id, "source": item.source, "summary": item.summary}
                for item in list(self.evidence.values())[-20:]
            ],
            "lessons": [
                {
                    "id": item.id,
                    "trigger": item.trigger,
                    "fix": item.fix,
                    "validation": item.validation,
                    "scope": item.scope,
                }
                for item in self.lessons[-8:]
            ],
            "constraints": [
                {"id": item.id, "text": item.text, "status": item.status, "note": item.note}
                for item in list(self.constraints.values())
            ],
            "plan": [
                {
                    "id": item.id,
                    "title": item.title,
                    "status": item.status,
                    "verification": item.verification,
                    "note": item.note,
                }
                for item in self.plan[-24:]
            ],
            "decisions": self.decisions[-20:],
            "deliveries": [
                {"path": item.path, "status": item.status, "size": item.size, "note": item.note}
                for item in list(self.deliveries.values())
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def _recent_task_notes(self) -> list[dict[str, str]]:
        notes: list[dict[str, str]] = []
        for lesson in self.lessons[-4:]:
            notes.append(
                {
                    "kind": "lesson",
                    "trigger": lesson.trigger,
                    "failure": lesson.failure,
                    "root_cause": lesson.root_cause,
                    "fix": lesson.fix,
                    "validation": lesson.validation,
                    "scope": lesson.scope,
                    "confidence": lesson.confidence,
                }
            )
        for decision in self.decisions[-4:]:
            notes.append({"kind": "decision", "summary": decision})
        for step in self.plan[-6:]:
            if step.note:
                notes.append(
                    {
                        "kind": "progress",
                        "milestone": step.title,
                        "status": step.status,
                        "note": step.note,
                    }
                )
        return notes[-12:]

    def verification_summary(self) -> str:
        """Build a clean verification input without self-assessment or decision chain."""

        payload = {
            "task": {
                "session": self.session,
                "instruction": self.instruction,
                "workdir": self.workdir,
            },
            "deliverables": [
                {"path": item.path, "status": item.status, "size": item.size}
                for item in list(self.deliveries.values())[-50:]
            ],
            "requirements": [
                {
                    "id": item.id,
                    "statement": item.statement,
                    "source": item.source,
                    "revision": item.revision,
                    "hard_constraint": item.hard_constraint,
                    "acceptance_test": item.acceptance_test,
                }
                for item in list(self.requirements.values())[-50:]
                if item.status != "superseded"
            ],
            "standards": [
                {
                    "code": item.code,
                    "edition": item.edition,
                    "clause": item.clause,
                    "source": item.source,
                    "applicability": item.applicability,
                }
                for item in list(self.standards.values())[-50:]
                if item.status != "superseded"
            ],
            "calculations": [
                {
                    "id": item.id,
                    "title": item.title,
                    "value": item.quantity.value,
                    "unit": item.quantity.unit,
                    "dimension": item.quantity.dimension,
                    "formula": item.formula,
                    "source_refs": item.source_refs,
                    "status": item.status,
                }
                for item in list(self.calculations.values())[-50:]
            ],
            "evidence": [
                {"id": item.id, "source": item.source, "summary": item.summary}
                for item in list(self.evidence.values())[-100:]
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
