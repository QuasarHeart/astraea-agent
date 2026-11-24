"""任务契约、约束、证据、计划和交付清单。"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from ..contracts import TaskEnvelope

ConstraintStatus = Literal["unknown", "satisfied", "violated", "inferred"]
EvidenceKind = Literal["instruction", "file", "derived", "model_assertion"]
StepStatus = Literal["pending", "running", "done", "failed", "skipped"]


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
    status: Literal["written", "verified", "missing", "invalid"] = "written"
    size: int | None = None
    sha256: str = ""
    note: str = ""


@dataclass(slots=True)
class TaskState:
    session: str
    workdir: str
    instruction: str
    contract: TaskContract
    constraints: dict[str, Constraint] = field(default_factory=dict)
    evidence: dict[str, Evidence] = field(default_factory=dict)
    plan: list[PlanStep] = field(default_factory=list)
    decisions: list[str] = field(default_factory=list)
    deliveries: dict[str, DeliveryItem] = field(default_factory=dict)
    archive: list[dict[str, Any]] = field(default_factory=list)
    final_summary: str = ""
    verifier_summary: str = ""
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
        status: Literal["written", "verified", "missing", "invalid"] = "written",
        size: int | None = None,
        sha256: str = "",
        note: str = "",
    ) -> DeliveryItem:
        item = DeliveryItem(path=path, status=status, size=size, sha256=sha256, note=note)
        self.deliveries[path] = item
        return item

    def apply_update(self, update: dict[str, Any]) -> None:
        """应用模型通过 update_task_state 提交的结构化更新。"""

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
                self.add_constraint(
                    str(item["text"]), source, status, str(item.get("note", ""))
                )

        evidence = update.get("evidence")
        if isinstance(evidence, list):
            for item in evidence:
                if not isinstance(item, dict) or not item.get("summary"):
                    continue
                kind = item.get("kind", "derived")
                if kind not in {"instruction", "file", "derived", "model_assertion"}:
                    kind = "derived"
                self.add_evidence(
                    kind, str(item.get("source", "model")), str(item["summary"])
                )

        plan = update.get("plan")
        if isinstance(plan, list):
            for item in plan:
                if not isinstance(item, dict) or not item.get("title"):
                    continue
                self.plan.append(
                    PlanStep(
                        id=f"s{len(self.plan) + 1}",
                        title=str(item["title"]),
                        verification=str(item.get("verification", "检查产出文件")),
                        status="pending",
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

    def prompt_summary(self) -> str:
        payload = {
            "contract": {
                "deliverables": self.contract.deliverables,
                "hard_constraints": self.contract.hard_constraints,
                "soft_objectives": self.contract.soft_objectives,
                "assumptions": self.contract.assumptions,
                "acceptance_criteria": self.contract.acceptance_criteria,
            },
            "constraints": [
                {"id": item.id, "text": item.text, "status": item.status, "note": item.note}
                for item in self.constraints.values()
            ],
            "plan": [
                {
                    "id": item.id,
                    "title": item.title,
                    "status": item.status,
                    "verification": item.verification,
                }
                for item in self.plan
            ],
            "decisions": self.decisions[-20:],
            "deliveries": [
                {"path": item.path, "status": item.status, "size": item.size, "note": item.note}
                for item in self.deliveries.values()
            ],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)
