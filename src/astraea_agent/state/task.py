"""Task contract, constraints, evidence, plan, and delivery list."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from ..contracts import Quantity, TaskEnvelope
from ..deliverables import delivery_spec_parts, is_contract_delivery
from .registries import (
    Calculation,
    Confidence,
    Lesson,
    RepositoryEntry,
    Requirement,
    RequirementStatus,
    StandardReference,
    VerificationStatus,
)

ConstraintStatus = Literal["unknown", "satisfied", "violated", "inferred"]
EvidenceKind = Literal["instruction", "file", "derived", "model_assertion"]
StepStatus = Literal["pending", "running", "done", "failed", "skipped"]


def _next_id(prefix: str, registry: dict[str, Any]) -> str:
    index = 1
    while f"{prefix}{index}" in registry:
        index += 1
    return f"{prefix}{index}"


def _first_value(item: dict[str, Any], *keys: str, default: Any = "") -> Any:
    for key in keys:
        value = item.get(key)
        if value is not None and value != "":
            return value
    return default


def _normalize_state_update(
    update: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, dict[str, int]]]:
    """Normalize common model field-name variants before applying state updates."""
    normalized = dict(update)
    stats: dict[str, dict[str, int]] = {}

    def normalize_records(
        key: str, aliases: dict[str, tuple[str, ...]], required: tuple[str, ...]
    ) -> None:
        raw = normalized.get(key)
        if raw is None:
            return
        items = raw if isinstance(raw, list) else [raw]
        accepted: list[dict[str, Any]] = []
        for source in items:
            if isinstance(source, str):
                source = {required[0]: source}
            if not isinstance(source, dict):
                continue
            item = dict(source)
            for target, names in aliases.items():
                if target not in item or item[target] in (None, ""):
                    value = _first_value(item, *names)
                    if value != "":
                        item[target] = value
            if all(item.get(name) not in (None, "") for name in required):
                accepted.append(item)
        normalized[key] = accepted
        stats[key] = {
            "received": len(items),
            "accepted": len(accepted),
            "ignored": len(items) - len(accepted),
        }

    normalize_records(
        "requirements",
        {
            "statement": (
                "statement",
                "description",
                "text",
                "requirement",
                "constraint",
                "condition",
            ),
            "title": ("title", "name", "short_title"),
            "source": ("source", "source_ref", "evidence", "reference"),
            "revision": ("revision", "version", "edition"),
            "acceptance_test": (
                "acceptance_test",
                "acceptance_condition",
                "acceptance",
                "verification",
                "test",
            ),
            "supersedes": ("supersedes", "supersedes_id", "replaces"),
            "confidence": ("confidence",),
            "hard_constraint": ("hard_constraint", "hard"),
        },
        ("statement",),
    )
    for item in normalized.get("requirements", []):
        item.setdefault("title", item["statement"])
        item.setdefault("source", "model")
        item.setdefault("status", "unknown")
        item.setdefault("hard_constraint", True)
        status = str(item.get("status", "")).casefold()
        if status in {"binding", "mandatory", "required", "applicable"}:
            item["status"] = "active"
            item["hard_constraint"] = True
        elif status in {"non-binding", "nonbinding", "optional", "advisory"}:
            item["status"] = "active"
            item["hard_constraint"] = False

    normalize_records(
        "plan",
        {
            "title": ("title", "name", "milestone", "action", "step"),
            "verification": ("verification", "evidence", "exit_condition", "acceptance", "check"),
            "status": ("status",),
            "note": ("note", "details"),
        },
        ("title",),
    )
    for item in normalized.get("plan", []):
        item.setdefault("verification", "Check output and record evidence")

    normalize_records(
        "constraints",
        {
            "text": ("text", "statement", "description", "constraint", "requirement"),
            "source": ("source", "source_ref", "evidence"),
        },
        ("text",),
    )
    normalize_records(
        "evidence",
        {
            "summary": ("summary", "text", "description", "finding"),
            "source": ("source", "source_ref", "path", "file"),
        },
        ("summary",),
    )
    normalize_records(
        "standards",
        {
            "code": ("code", "standard", "name", "title"),
            "edition": ("edition", "version", "revision"),
            "source": ("source", "source_ref", "reference"),
        },
        ("code",),
    )
    normalize_records(
        "calculations",
        {
            "title": ("title", "name"),
            "value": ("value", "result"),
            "unit": ("unit", "units"),
            "dimension": ("dimension", "dimensions"),
            "formula": ("formula", "equation"),
            "source_refs": ("source_refs", "sources", "references"),
        },
        ("formula", "value", "unit", "dimension"),
    )
    normalized["calculations"] = [
        item
        for item in normalized.get("calculations", [])
        if isinstance(item.get("dimension"), list) and len(item["dimension"]) == 7
    ]
    if "calculations" in stats:
        stats["calculations"]["accepted"] = len(normalized["calculations"])
        stats["calculations"]["ignored"] = stats["calculations"]["received"] - len(
            normalized["calculations"]
        )
    normalize_records(
        "deliveries",
        {"path": ("path", "file_path", "output_path"), "note": ("note", "description", "format")},
        ("path",),
    )
    normalize_records(
        "lessons",
        {"fix": ("fix", "technique", "recommendation", "lesson")},
        ("fix",),
    )

    # Flat contract fields are the canonical model-facing shape. Keep nested
    # contract normalization for direct callers and older stored updates.
    contract = update.get("contract")
    contract = dict(contract) if isinstance(contract, dict) else {}
    for target in (
        "deliverables",
        "hard_constraints",
        "soft_objectives",
        "assumptions",
        "acceptance_criteria",
    ):
        if target in update and target not in contract:
            contract[target] = update[target]
    if contract:
        normalized["contract"] = contract
    if isinstance(contract, dict):
        nested_requirements = contract.get("requirements")
        if "requirements" not in update and nested_requirements is not None:
            normalized["requirements"] = nested_requirements
            normalize_records(
                "requirements",
                {
                    "statement": (
                        "statement",
                        "description",
                        "text",
                        "requirement",
                        "constraint",
                        "condition",
                    ),
                    "title": ("title", "name", "short_title"),
                    "source": ("source", "source_ref", "evidence", "reference"),
                    "revision": ("revision", "version", "edition"),
                    "acceptance_test": (
                        "acceptance_test",
                        "acceptance_condition",
                        "acceptance",
                        "verification",
                        "test",
                    ),
                    "supersedes": ("supersedes", "supersedes_id", "replaces"),
                    "confidence": ("confidence",),
                },
                ("statement",),
            )
        for target, aliases in {
            "deliverables": ("deliverables", "outputs"),
            "hard_constraints": ("hard_constraints", "constraints"),
            "soft_objectives": ("soft_objectives", "objectives"),
            "assumptions": ("assumptions",),
            "acceptance_criteria": ("acceptance_criteria", "acceptance", "criteria"),
        }.items():
            if target not in contract:
                value = _first_value(contract, *aliases)
                if value != "":
                    contract = dict(contract)
                    contract[target] = value
        if contract is not update.get("contract"):
            normalized["contract"] = contract

    if "plan" not in update:
        for alias in ("milestones", "steps"):
            if alias in update:
                normalized["plan"] = update[alias]
                normalize_records(
                    "plan",
                    {
                        "title": ("title", "name", "milestone", "action", "step"),
                        "verification": (
                            "verification",
                            "evidence",
                            "exit_condition",
                            "acceptance",
                            "check",
                        ),
                        "status": ("status",),
                        "note": ("note", "details"),
                    },
                    ("title",),
                )
                for item in normalized["plan"]:
                    item.setdefault("verification", "Check output and record evidence")
                break

    for alias in ("assumptions_notes", "notes"):
        extra_raw = normalized.get(alias)
        if extra_raw in (None, ""):
            continue
        extra_items = (
            [str(entry) for entry in extra_raw if str(entry).strip()]
            if isinstance(extra_raw, list)
            else [str(extra_raw)]
        )
        if not extra_items:
            continue
        existing_decisions = normalized.get("decisions")
        decision_list = (
            [str(entry) for entry in existing_decisions if entry]
            if isinstance(existing_decisions, list)
            else []
        )
        normalized["decisions"] = [*decision_list, *extra_items]
        if alias == "assumptions_notes":
            contract_dict = (
                dict(normalized["contract"]) if isinstance(normalized.get("contract"), dict) else {}
            )
            assumptions = contract_dict.get("assumptions")
            assumption_list = (
                [str(entry) for entry in assumptions if entry]
                if isinstance(assumptions, list)
                else []
            )
            for note in extra_items:
                if note not in assumption_list:
                    assumption_list.append(note)
            contract_dict["assumptions"] = assumption_list
            normalized["contract"] = contract_dict

    for item in normalized.get("requirements", []):
        status = str(item.get("status", "")).casefold()
        if status in {"binding", "mandatory", "required", "applicable"}:
            item["status"] = "active"
            item.setdefault("hard_constraint", True)
        elif status in {"non-binding", "nonbinding", "optional", "advisory"}:
            item["status"] = "active"
            item["hard_constraint"] = False

    normalize_records(
        "requirement_statuses",
        {
            "id": ("id", "requirement_id"),
            "status": ("status", "verification_status"),
            "evidence_ids": ("evidence_ids",),
            "note": ("note", "verification_note"),
        },
        ("id", "status"),
    )

    return normalized, stats


@dataclass(slots=True)
class TaskContract:
    goal: str
    deliverables: list[str] = field(default_factory=list)
    delivery_descriptions: dict[str, str] = field(default_factory=dict)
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
    requirement_id: str = ""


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
    graded: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class SolverCandidate:
    id: str
    problem_hash: str
    solver: str
    feasible: bool
    objective_value: float | None
    violation_count: int
    variables: dict[str, float] = field(default_factory=dict)
    constraint_status: dict[str, bool] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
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
    workspace_summary: str = ""
    constraints: dict[str, Constraint] = field(default_factory=dict)
    evidence: dict[str, Evidence] = field(default_factory=dict)
    plan: list[PlanStep] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    deliveries: dict[str, DeliveryItem] = field(default_factory=dict)
    solver_candidates: list[SolverCandidate] = field(default_factory=list)
    archive: list[dict[str, Any]] = field(default_factory=list)
    final_summary: str = ""
    verifier_summary: str = ""
    current_phase: str = "received"
    phase_status: dict[str, str] = field(default_factory=dict)
    context_generation: int = 0
    context_summary: str = ""
    context_summary_anchors: str = ""
    context_summary_user_messages: str = ""
    context_summary_covered_messages: int = 0
    context_summary_fingerprint: str = ""
    context_summary_generation: int = 0
    context_summary_updated_at: float | None = None
    context_summary_retry_after: float = 0.0
    context_summary_failures: int = 0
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
        requirement_id: str = "",
        evidence_ids: list[str] | None = None,
    ) -> Constraint:
        constraint = Constraint(
            id=f"c{len(self.constraints) + 1}",
            text=text,
            source=source,
            status=status,
            evidence_ids=list(evidence_ids or []),
            note=note,
            requirement_id=requirement_id,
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
        incoming_meta = dict(metadata or {})
        digest = (
            hashlib.sha256(content).hexdigest()
            if content is not None
            else str(incoming_meta.get("sha256", ""))
        )
        if kind == "file":
            existing = next(
                (
                    item
                    for item in self.evidence.values()
                    if item.kind == "file" and item.source == source
                ),
                None,
            )
            if existing is not None:
                same_digest = bool(digest and existing.sha256 == digest)
                if (
                    same_digest
                    and existing.metadata.get("excerpt_complete")
                    and not incoming_meta.get("excerpt_complete")
                ):
                    # A later paged inspection must never replace a complete
                    # full-file evidence record with a partial slice.
                    existing.summary = summary[:4000]
                    return existing
                existing.summary = summary[:4000]
                if digest:
                    existing.sha256 = digest
                existing.metadata = incoming_meta
                return existing
        item = Evidence(
            id=f"e{len(self.evidence) + 1}",
            kind=kind,
            source=source,
            summary=summary[:4000],
            sha256=digest,
            metadata=incoming_meta,
        )
        self.evidence[item.id] = item
        return item

    def is_graded_delivery(self, path: str) -> bool:
        return is_contract_delivery(path, self.contract, self.workdir)

    def graded_deliveries(self) -> list[DeliveryItem]:
        return [item for item in self.deliveries.values() if item.graded]

    def mark_delivery(
        self,
        path: str,
        status: Literal["written", "packaged", "verified", "missing", "invalid"] = "written",
        size: int | None = None,
        sha256: str = "",
        note: str = "",
        metadata: dict[str, Any] | None = None,
        graded: bool | None = None,
    ) -> DeliveryItem:
        for evidence_item in self.evidence.values():
            if evidence_item.kind == "file" and evidence_item.source == path:
                if evidence_item.sha256 and sha256 and evidence_item.sha256 != sha256:
                    evidence_item.metadata.pop("excerpt", None)
                    evidence_item.metadata["excerpt_complete"] = False
                    evidence_item.metadata["stale_after_write"] = True
                    evidence_item.sha256 = sha256
                elif sha256 and not evidence_item.sha256:
                    # Model-created file evidence often has no content hash. Bind
                    # it to the first authoritative fingerprint instead of marking
                    # it stale immediately; later hash changes still invalidate it.
                    evidence_item.sha256 = sha256
        item = DeliveryItem(
            path=path,
            status=status,
            size=size,
            sha256=sha256,
            note=note,
            graded=self.is_graded_delivery(path) if graded is None else graded,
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

    def set_requirement_verification(
        self,
        requirement_id: str,
        status: VerificationStatus,
        evidence_ids: list[str] | None = None,
        note: str = "",
    ) -> bool:
        requirement = self.requirements.get(requirement_id)
        if requirement is None:
            return False
        if status not in {"unknown", "satisfied", "violated", "inferred"}:
            status = "unknown"
        requirement.verification_status = status
        requirement.evidence_ids = list(evidence_ids or [])
        requirement.verification_note = note
        requirement.verified_at = time.time()
        constraint = next(
            (
                item
                for item in self.constraints.values()
                if item.requirement_id == requirement_id
            ),
            None,
        )
        if constraint is None:
            self.add_constraint(
                requirement.statement,
                requirement.source,
                status,
                note,
                requirement_id=requirement_id,
                evidence_ids=requirement.evidence_ids,
            )
        else:
            constraint.status = status
            constraint.evidence_ids = list(requirement.evidence_ids)
            constraint.note = note
        return True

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

    def apply_update(self, update: dict[str, Any]) -> dict[str, Any]:
        """Normalize, apply, and report structured model updates."""
        update, normalized_counts = _normalize_state_update(update)
        goal_before = self.contract.goal
        contract_before = {
            name: list(getattr(self.contract, name))
            for name in (
                "deliverables",
                "hard_constraints",
                "soft_objectives",
                "assumptions",
                "acceptance_criteria",
            )
        }
        before = {
            "requirements": len(self.requirements),
            "standards": len(self.standards),
            "plan": len(self.plan),
            "evidence": len(self.evidence),
            "constraints": len(self.constraints),
            "calculations": len(self.calculations),
            "deliveries": len(self.deliveries),
            "lessons": len(self.lessons),
        }

        goal = update.get("goal")
        if isinstance(goal, str) and goal.strip():
            self.contract.goal = goal.strip()
        contract = update.get("contract")
        if isinstance(contract, dict):
            for name in (
                "hard_constraints",
                "soft_objectives",
                "assumptions",
                "acceptance_criteria",
            ):
                values = contract.get(name)
                if isinstance(values, list):
                    setattr(self.contract, name, [str(value) for value in values])
            values = contract.get("deliverables")
            if isinstance(values, list):
                paths: list[str] = []
                descriptions: dict[str, str] = {}
                for value in values:
                    path, description = delivery_spec_parts(value)
                    if not path or path in paths:
                        continue
                    paths.append(path)
                    if description:
                        descriptions[path] = description
                self.contract.deliverables = paths
                self.contract.delivery_descriptions = descriptions
                for delivery in self.deliveries.values():
                    delivery.graded = self.is_graded_delivery(delivery.path)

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

        deliveries = update.get("deliveries")
        if isinstance(deliveries, list):
            for item in deliveries:
                if not isinstance(item, dict) or not item.get("path"):
                    continue
                self.mark_delivery(str(item["path"]), note=str(item.get("note", "")))

        open_questions = update.get("open_questions")
        if isinstance(open_questions, list):
            for question in open_questions:
                text = str(question).strip()
                if text and text not in self.open_questions:
                    self.open_questions.append(text)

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
                requested_requirement_id = str(item["id"]) if item.get("id") else None
                existing_id = (
                    requested_requirement_id
                    if requested_requirement_id in self.requirements
                    else None
                )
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
                    hard_constraint=bool(item.get("hard_constraint", item.get("hard", True))),
                    acceptance_test=str(item.get("acceptance_test", "")),
                    confidence=str(item.get("confidence", "explicit")),
                    item_id=existing_id or requested_requirement_id,
                    replace=existing_id is not None,
                )

        requirement_statuses = update.get("requirement_statuses")
        valid_status_updates = 0
        if isinstance(requirement_statuses, list):
            for item in requirement_statuses:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                evidence_raw = item.get("evidence_ids", [])
                evidence_ids = (
                    [str(value) for value in evidence_raw]
                    if isinstance(evidence_raw, list)
                    else []
                )
                if self.set_requirement_verification(
                    str(item["id"]),
                    cast(VerificationStatus, str(item.get("status", "unknown"))),
                    evidence_ids,
                    str(item.get("note", "")),
                ):
                    valid_status_updates += 1
        if "requirement_statuses" in normalized_counts:
            normalized_counts["requirement_statuses"]["accepted"] = valid_status_updates
            normalized_counts["requirement_statuses"]["ignored"] = max(
                0,
                normalized_counts["requirement_statuses"].get("received", 0)
                - valid_status_updates,
            )

        standards = update.get("standards")
        if isinstance(standards, list):
            for item in standards:
                if not isinstance(item, dict) or not item.get("code"):
                    continue
                code = str(item["code"])
                requested_standard_id = str(item["id"]) if item.get("id") else None
                existing_id = (
                    requested_standard_id
                    if requested_standard_id in self.standards
                    else None
                )
                if existing_id is None:
                    existing_id = next(
                        (key for key, value in self.standards.items() if value.code == code),
                        None,
                    )
                self.add_standard(
                    code=code,
                    title=str(item.get("title", code)),
                    edition=str(item.get("edition", "unknown")),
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
                requested_calculation_id = str(item["id"]) if item.get("id") else None
                existing_id = (
                    requested_calculation_id
                    if requested_calculation_id in self.calculations
                    else None
                )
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

        after = {
            "requirements": len(self.requirements),
            "standards": len(self.standards),
            "plan": len(self.plan),
            "evidence": len(self.evidence),
            "constraints": len(self.constraints),
            "calculations": len(self.calculations),
            "deliveries": len(self.deliveries),
            "lessons": len(self.lessons),
        }
        accepted_records = sum(counts.get("accepted", 0) for counts in normalized_counts.values())
        contract_updates = {
            name: len(values)
            for name, values in contract_before.items()
            if values != getattr(self.contract, name)
        }
        if self.contract.goal != goal_before:
            contract_updates["goal"] = 1
        contract_fields = dict(contract_updates)
        contract = update.get("contract")
        if isinstance(contract, dict):
            contract_fields.update(
                {
                    name: len(values)
                    for name in contract_before
                    if isinstance((values := contract.get(name)), list) and values
                }
            )
        added = {key: max(0, after[key] - before[key]) for key in after}
        current_state = {
            "contract": {
                "goal": self.contract.goal,
                **{name: list(getattr(self.contract, name)) for name in contract_before},
            },
            "open_questions": list(self.open_questions),
            "requirements": [
                {
                    "id": item.id,
                    "title": item.title,
                    "statement": item.statement,
                    "source": item.source,
                    "revision": item.revision,
                    "status": item.status,
                    "acceptance_test": item.acceptance_test,
                    "verification_status": item.verification_status,
                    "evidence_ids": list(item.evidence_ids),
                    "verification_note": item.verification_note,
                }
                for item in list(self.requirements.values())[-30:]
            ],
            "plan": [
                {
                    "id": item.id,
                    "title": item.title,
                    "status": item.status,
                    "verification": item.verification,
                }
                for item in self.plan[-24:]
            ],
            "source_note_index": self._source_note_index(),
        }
        return {
            "counts": after,
            "added": added,
            "normalized": normalized_counts,
            "contract_updated": contract_updates,
            "contract_fields": contract_fields,
            "accepted_records": accepted_records,
            "applied_anything": bool(
                accepted_records
                or contract_fields
                or any(added.values())
                or update.get("decisions")
                or update.get("open_questions")
                or valid_status_updates
            ),
            "current_state": current_state,
        }

    def add_solver_candidate(
        self,
        *,
        problem_hash: str,
        solver: str,
        feasible: bool,
        objective_value: float | None,
        violation_count: int,
        variables: dict[str, float],
        constraint_status: dict[str, bool],
        metadata: dict[str, Any] | None = None,
    ) -> SolverCandidate:
        candidate = SolverCandidate(
            id=f"sol{len(self.solver_candidates) + 1}",
            problem_hash=problem_hash,
            solver=solver,
            feasible=feasible,
            objective_value=objective_value,
            violation_count=violation_count,
            variables=dict(variables),
            constraint_status=dict(constraint_status),
            metadata=dict(metadata or {}),
        )
        self.solver_candidates.append(candidate)
        return candidate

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
                "goal_preserved": bool(self.contract.goal),
                "deliverables": list(self.contract.deliverables),
                "delivery_descriptions": dict(self.contract.delivery_descriptions),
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
                    "verification_status": item.verification_status,
                    "evidence_ids": list(item.evidence_ids),
                    "verification_note": item.verification_note,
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
                **({"workspace_map": self.workspace_summary} if self.workspace_summary else {}),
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
            "source_notes": self._render_source_notes(),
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
                {
                    "id": item.id,
                    "requirement_id": item.requirement_id,
                    "text": item.text,
                    "status": item.status,
                    "evidence_ids": list(item.evidence_ids),
                    "note": item.note,
                }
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
            "open_questions": self.open_questions[-20:],
            "deliveries": [
                {
                    "path": item.path,
                    "status": item.status,
                    "size": item.size,
                    "graded": item.graded,
                    "note": item.note,
                }
                for item in list(self.deliveries.values())
            ],
            "solver_candidates": [
                {
                    "id": item.id,
                    "problem_hash": item.problem_hash,
                    "solver": item.solver,
                    "feasible": item.feasible,
                    "objective_value": item.objective_value,
                    "violation_count": item.violation_count,
                    "variables": dict(item.variables),
                    "constraint_status": dict(item.constraint_status),
                }
                for item in self.solver_candidates
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def _source_note_index(self) -> list[dict[str, Any]]:
        return [
            {
                "source": item.source,
                "sha256": item.sha256,
                "size": item.metadata.get("size"),
                "excerpt_available": bool(item.metadata.get("excerpt")),
                "excerpt_chars": len(str(item.metadata.get("excerpt", ""))),
                "excerpt_complete": bool(item.metadata.get("excerpt_complete")),
                "total_lines": item.metadata.get("total_lines"),
                "returned_from_line": item.metadata.get("returned_from_line"),
                "returned_through_line": item.metadata.get("returned_through_line"),
            }
            for item in reversed(list(self.evidence.values()))
            if item.kind == "file"
        ]

    def _render_source_notes(self) -> list[dict[str, Any]]:
        notes: list[dict[str, Any]] = []
        for item in reversed(list(self.evidence.values())):
            if item.kind != "file" or not item.metadata.get("excerpt"):
                continue
            notes.append(
                {
                    "source": item.source,
                    "sha256": item.sha256,
                    "size": item.metadata.get("size"),
                    "excerpt_complete": bool(item.metadata.get("excerpt_complete")),
                    "excerpt": str(item.metadata.get("excerpt", "")),
                    "total_lines": item.metadata.get("total_lines"),
                    "returned_from_line": item.metadata.get("returned_from_line"),
                    "returned_through_line": item.metadata.get("returned_through_line"),
                    "preview_only": False,
                }
            )
        return notes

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
                "open_questions": self.open_questions[-20:],
            },
            "deliverables": [
                {"path": item.path, "status": item.status, "size": item.size, "graded": item.graded}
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
                    "verification_status": item.verification_status,
                    "evidence_ids": list(item.evidence_ids),
                    "verification_note": item.verification_note,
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
