"""单位、量纲、标准、需求和交付的确定性检查。"""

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
                    "未登记交付文件",
                    "delivery_manifest",
                )
            )
        for delivery in state.deliveries.values():
            if delivery.status in {"missing", "invalid"}:
                issues.append(
                    ValidationIssue(
                        "error",
                        "delivery_missing",
                        f"交付文件不可用: {delivery.path}",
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
                        f"文件解析失败: {delivery.path}",
                        delivery.path,
                    )
                )
            elif artifact_status == "unsupported":
                issues.append(
                    ValidationIssue(
                        "warning",
                        "artifact_unsupported",
                        f"文件类型暂不支持结构化解析: {delivery.path}",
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
                        f"计算 {calculation.id} 使用未知单位: {calculation.quantity.unit}",
                        calculation.id,
                    )
                )
            elif list(spec.dimension) != calculation.quantity.dimension:
                issues.append(
                    ValidationIssue(
                        "error",
                        "dimension_mismatch",
                        f"计算 {calculation.id} 的单位与量纲不一致",
                        calculation.id,
                    )
                )
            if not calculation.source_refs:
                issues.append(
                    ValidationIssue(
                        "warning",
                        "missing_source",
                        f"计算 {calculation.id} 缺少来源",
                        calculation.id,
                    )
                )
            if calculation.status == "failed":
                issues.append(
                    ValidationIssue(
                        "error",
                        "calculation_failed",
                        f"计算 {calculation.id} 验证失败",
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
                        f"硬需求 {requirement.id} 缺少验收条件",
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
                        f"标准 {standard.code} 缺少 {', '.join(missing)}",
                        standard.source,
                    )
                )
        return issues


def format_issues(issues: list[ValidationIssue]) -> str:
    if not issues:
        return "确定性检查未发现问题"
    return "\n".join(
        f"- [{issue.severity}] {issue.code}: {issue.message} ({issue.source})"
        for issue in issues
    )
