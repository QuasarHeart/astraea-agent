"""In-task experience recording tool."""

from __future__ import annotations

from typing import Any

from .registry import ToolContext


async def record_lesson(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    if not str(args.get("fix", "")).strip():
        raise ValueError("fix must not be empty")
    lesson = ctx.state.add_lesson(
        trigger=str(args.get("trigger", "")),
        failure=str(args.get("failure", "")),
        root_cause=str(args.get("root_cause", "")),
        fix=str(args["fix"]),
        validation=str(args.get("validation", "")),
        scope=str(args.get("scope", "current_task")),
        confidence=str(args.get("confidence", "inferred")),
    )
    return f"Recorded in-task lesson {lesson.id}", {"lesson_id": lesson.id}


RECORD_LESSON_SCHEMA = {
    "type": "object",
    "properties": {
        "trigger": {"type": "string"},
        "failure": {"type": "string"},
        "root_cause": {"type": "string"},
        "fix": {"type": "string", "minLength": 1},
        "validation": {"type": "string"},
        "scope": {"type": "string", "default": "current_task"},
        "confidence": {"type": "string", "enum": ["explicit", "inferred", "unknown"]},
    },
    "required": ["fix"],
    "additionalProperties": False,
}
