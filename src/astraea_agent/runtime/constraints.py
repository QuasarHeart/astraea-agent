"""Generic hard-constraint ledger and verifier finding reconciliation."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, cast

from ..state import Requirement, TaskState
from ..state.registries import VerificationStatus
from ..structured import (
    VERIFIER_SCHEMA,
    StructuredOutputError,
    extract_json_values,
    validate_structured,
)


@dataclass(frozen=True, slots=True)
class LedgerSummary:
    total: int
    satisfied: int
    inferred: int
    violated: int
    pending: int


class ConstraintLedger:
    """Read and update requirement verification without task-specific rules."""

    def __init__(self, state: TaskState) -> None:
        self.state = state

    def hard_requirements(self) -> list[Requirement]:
        return [
            item
            for item in self.state.requirements.values()
            if item.hard_constraint
            and item.status not in {"superseded", "rejected"}
        ]

    def valid_evidence_ids(self, requirement: Requirement) -> list[str]:
        return [
            item
            for item in requirement.evidence_ids
            if item in self.state.evidence
            and not self.state.evidence[item].metadata.get("stale_after_write")
        ]

    def is_resolved(self, requirement: Requirement) -> bool:
        return (
            requirement.verification_status in {"satisfied", "inferred"}
            and bool(self.valid_evidence_ids(requirement))
        )

    def pending(self) -> list[Requirement]:
        return [
            item
            for item in self.hard_requirements()
            if item.verification_status != "violated" and not self.is_resolved(item)
        ]

    def violated(self) -> list[Requirement]:
        return [
            item
            for item in self.hard_requirements()
            if item.verification_status == "violated"
        ]

    def all_resolved(self) -> bool:
        requirements = self.hard_requirements()
        return bool(requirements) and all(self.is_resolved(item) for item in requirements)

    def summary(self) -> LedgerSummary:
        requirements = self.hard_requirements()
        return LedgerSummary(
            total=len(requirements),
            satisfied=sum(
                item.verification_status == "satisfied" and self.is_resolved(item)
                for item in requirements
            ),
            inferred=sum(
                item.verification_status == "inferred" and self.is_resolved(item)
                for item in requirements
            ),
            violated=sum(item.verification_status == "violated" for item in requirements),
            pending=len(self.pending()),
        )

    def blockers(self) -> list[str]:
        blockers: list[str] = []
        for requirement in self.hard_requirements():
            if requirement.verification_status == "violated":
                blockers.append(
                    f"Requirement {requirement.id} violated: {requirement.statement}"
                )
            elif not self.valid_evidence_ids(requirement):
                blockers.append(
                    f"Requirement {requirement.id} lacks evidence: {requirement.statement}"
                )
            elif not self.is_resolved(requirement):
                blockers.append(
                    f"Requirement {requirement.id} is not verified: {requirement.statement}"
                )
        for constraint in self.state.constraints.values():
            if constraint.requirement_id or constraint.status != "violated":
                continue
            blockers.append(f"Constraint violated: {constraint.text}")
        return blockers

    def apply_verifier_report(self, report: str, observer: Any | None = None) -> int:
        """Map requirement-ID findings into the authoritative state with evidence."""
        payload: dict[str, Any] | None = None
        for candidate in reversed(extract_json_values(report)):
            if not isinstance(candidate, dict):
                continue
            try:
                validate_structured(candidate, VERIFIER_SCHEMA)
            except StructuredOutputError:
                continue
            payload = candidate
            break
        if payload is None:
            return 0
        updated = 0
        for finding in payload.get("findings", []):
            if not isinstance(finding, dict):
                continue
            requirement_id = str(finding.get("requirement_id", "")).strip()
            requirement = self.state.requirements.get(requirement_id)
            if requirement is None:
                continue
            severity = str(finding.get("severity", "unresolved"))
            status = cast(
                VerificationStatus,
                {
                    "verified": "satisfied",
                    "inferred": "inferred",
                    "violated": "violated",
                    "unresolved": "unknown",
                }.get(severity, "unknown"),
            )
            detail = str(finding.get("detail", ""))
            evidence = self.state.add_evidence(
                "derived",
                f"verifier:{requirement_id}",
                detail,
                metadata={
                    "requirement_id": requirement_id,
                    "path": str(finding.get("path", "")),
                    "severity": severity,
                    "verified_at": time.time(),
                },
            )
            if self.state.set_requirement_verification(
                requirement_id,
                status,
                [evidence.id],
                detail,
            ):
                updated += 1
                if observer is not None:
                    observer.audit_event(
                        "constraint.verifier_updated",
                        requirement_id=requirement_id,
                        status=status,
                        evidence_id=evidence.id,
                    )
        return updated
