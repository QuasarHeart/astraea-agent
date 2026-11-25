"""Lightweight engineering workboard (replaces oversized state forms)."""

from __future__ import annotations

from typing import Any

from .registry import ToolContext


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


async def manage_workboard(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    applied: list[str] = []
    deliverables = args.get("deliverables")
    if isinstance(deliverables, list):
        for item in deliverables:
            if isinstance(item, dict) and item.get("path"):
                ctx.state.mark_delivery(str(item["path"]), note=str(item.get("acceptance", "")))
                applied.append(f"deliverable {item['path']}")
            elif isinstance(item, str) and item:
                ctx.state.mark_delivery(item)
                applied.append(f"deliverable {item}")
    constraints = args.get("hard_constraints")
    if isinstance(constraints, list):
        for item in constraints:
            if isinstance(item, dict) and item.get("text"):
                status = str(item.get("status", "unknown"))
                if status not in {"unknown", "satisfied", "violated", "inferred"}:
                    status = "unknown"
                ctx.state.add_constraint(
                    str(item["text"]),
                    source=str(item.get("source", "workboard")),
                    status=status,  # type: ignore[arg-type]
                    note=str(item.get("note", "")),
                )
                applied.append("hard_constraint")
            elif isinstance(item, str) and item:
                ctx.state.add_constraint(item, source="workboard")
                applied.append("hard_constraint")
    checklist = args.get("checklist")
    if isinstance(checklist, list):
        for item in checklist:
            if isinstance(item, dict) and item.get("title"):
                from ..state import PlanStep

                ctx.state.plan.append(
                    PlanStep(
                        id=f"s{len(ctx.state.plan) + 1}",
                        title=str(item["title"]),
                        verification=str(item.get("verification", "Check output files")),
                        status="pending",
                    )
                )
                applied.append(f"checklist {item['title']}")
            elif isinstance(item, str) and item:
                from ..state import PlanStep

                ctx.state.plan.append(
                    PlanStep(
                        id=f"s{len(ctx.state.plan) + 1}",
                        title=item,
                        verification="Check output files",
                        status="pending",
                    )
                )
                applied.append(f"checklist {item}")
    notes = args.get("notes")
    if isinstance(notes, list):
        for note in notes:
            if note:
                ctx.state.decisions.append(str(note))
                applied.append("note")
    if not applied:
        raise ValueError("workboard update is empty")
    summary = (
        f"Workboard updated ({len(applied)} items). "
        f"Deliverables={len(ctx.state.deliveries)}, constraints={len(ctx.state.constraints)}, "
        f"plan_steps={len(ctx.state.plan)}."
    )
    return summary, {
        "deliverables": len(ctx.state.deliveries),
        "constraints": len(ctx.state.constraints),
        "plan_steps": len(ctx.state.plan),
        "applied": len(applied),
    }


WORKBOARD_SCHEMA = _schema(
    {
        "deliverables": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "acceptance": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
        "hard_constraints": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "source": {"type": "string"},
                    "status": {"type": "string"},
                    "note": {"type": "string"},
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        },
        "checklist": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"title": {"type": "string"}, "verification": {"type": "string"}},
                "required": ["title"],
                "additionalProperties": False,
            },
        },
        "notes": {"type": "array", "items": {"type": "string"}},
    },
    [],
)
