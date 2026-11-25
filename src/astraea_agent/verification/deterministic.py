"""Deterministic checks for units, dimensions, standards, requirements, and deliveries."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Literal

from ..parsing.units import unit_spec
from ..state import TaskState


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    severity: Literal["error", "warning", "info"]
    code: str
    message: str
    source: str = ""


class DeterministicVerifier:
    def run(self, state: TaskState) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []
        if not state.deliveries:
            requires_files = any(
                path.startswith("/") or PurePosixPath(path).suffix
                for path in state.contract.deliverables
            )
            issues.append(
                ValidationIssue(
                    "error" if requires_files else "warning",
                    "no_deliveries",
                    "No deliveries registered",
                    "delivery_manifest",
                )
            )
        for delivery in state.deliveries.values():
            if delivery.status in {"missing", "invalid"}:
                issues.append(
                    ValidationIssue(
                        "error",
                        "delivery_missing",
                        f"Delivery file unavailable: {delivery.path}",
                        delivery.path,
                    )
                )
            artifact = delivery.metadata.get("artifact", {})
            artifact_status = artifact.get("status")
            if artifact_status == "failed":
                issues.append(
                    ValidationIssue(
                        "error",
                        "artifact_parse_failed",
                        f"File parsing failed: {delivery.path}",
                        delivery.path,
                    )
                )
            elif artifact_status == "unsupported":
                issues.append(
                    ValidationIssue(
                        "warning",
                        "artifact_unsupported",
                        f"File type not yet supported for structured parsing: {delivery.path}",
                        delivery.path,
                    )
                )

        for calculation in state.calculations.values():
            spec = unit_spec(calculation.quantity.unit)
            if spec is None:
                issues.append(
                    ValidationIssue(
                        "error",
                        "unknown_unit",
                        f"Calculation {calculation.id} unknown unit: {calculation.quantity.unit}",
                        calculation.id,
                    )
                )
            elif list(spec.dimension) != calculation.quantity.dimension:
                issues.append(
                    ValidationIssue(
                        "error",
                        "dimension_mismatch",
                        f"Calculation {calculation.id} has inconsistent units/dimensions",
                        calculation.id,
                    )
                )
            if not calculation.source_refs:
                issues.append(
                    ValidationIssue(
                        "warning",
                        "missing_source",
                        f"Calculation {calculation.id} lacks a source",
                        calculation.id,
                    )
                )
            if calculation.status == "failed":
                issues.append(
                    ValidationIssue(
                        "error",
                        "calculation_failed",
                        f"Calculation {calculation.id} failed validation",
                        calculation.id,
                    )
                )

        for requirement in state.requirements.values():
            if requirement.status == "superseded":
                continue
            if requirement.hard_constraint and not requirement.acceptance_test:
                issues.append(
                    ValidationIssue(
                        "warning",
                        "missing_acceptance",
                        f"Hard requirement {requirement.id} lacks acceptance criteria",
                        requirement.source,
                    )
                )

        for standard in state.standards.values():
            if standard.status == "superseded":
                continue
            missing = [
                name
                for name, value in (
                    ("edition", standard.edition),
                    ("clause", standard.clause),
                    ("source", standard.source),
                )
                if not value
            ]
            if missing:
                issues.append(
                    ValidationIssue(
                        "warning",
                        "incomplete_standard",
                        f"Standard {standard.code} missing {', '.join(missing)}",
                        standard.source,
                    )
                )
        return issues


def format_issues(issues: list[ValidationIssue]) -> str:
    if not issues:
        return "Deterministic checks found no issues"
    return "\n".join(
        f"- [{issue.severity}] {issue.code}: {issue.message} ({issue.source})" for issue in issues
    )
