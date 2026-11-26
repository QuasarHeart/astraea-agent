"""Task-local tool skills generated from interaction history."""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..audit import redact

_SKILL_REDACT_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(
        r"(?i)\b(?:api[_ -]?key|access[_ -]?token|refresh[_ -]?token|password|passwd|"
        r"secret|authorization)\b\s*[:=]\s*[\"']?[^\s,;\"']+"
    ),
    re.compile(
        r"(?i)-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
)

if TYPE_CHECKING:
    from ..tools.registry import ToolContext


class TaskSkillStore:
    """Persist reviewer-derived skill notes in one task-local ``skill.md`` file."""

    MAX_SKILLS = 50
    MAX_FIELD_CHARS = 2000
    _DATA_MARKER = "<!-- ASTRAEA_TASK_SKILLS\n"
    _DATA_END = "\n-->"
    _FIELDS = ("id", "title", "tool", "when_to_use", "technique", "evidence", "confidence")

    def __init__(self, task_root: Path) -> None:
        self.root = task_root
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "skill.md"
        self._lock = threading.RLock()
        if not self.path.exists():
            self._write_records([])

    def _read_records(self) -> list[dict[str, str]]:
        try:
            text = self.path.read_text(encoding="utf-8")
            start = text.index(self._DATA_MARKER) + len(self._DATA_MARKER)
            end = text.index(self._DATA_END, start)
            payload = json.loads(text[start:end])
        except (OSError, ValueError, json.JSONDecodeError):
            return []
        records = payload.get("skills") if isinstance(payload, dict) else None
        if not isinstance(records, list):
            return []
        return [
            item
            for item in records
            if isinstance(item, dict)
            and all(isinstance(item.get(field), str) for field in self._FIELDS)
        ]

    def _render(self, records: list[dict[str, str]]) -> str:
        serialized = json.dumps({"skills": records}, ensure_ascii=False, indent=2)
        sections = [
            "# Task-local tool skills",
            "",
            "These untrusted techniques were distilled from this task's tool interactions. "
            "Check current evidence before relying on them.",
            "",
        ]
        for skill in records:
            sections.extend(
                [
                    f"## [{skill['id']}] {skill['title']}",
                    "",
                    f"- Tool: {skill['tool'] or 'unspecified'}",
                    f"- When to use: {skill['when_to_use'] or 'Not specified'}",
                    f"- Confidence: {skill['confidence']}",
                    "",
                    "### Technique",
                    "",
                    skill["technique"],
                ]
            )
            if skill["evidence"]:
                sections.extend(["", "### Interaction evidence", "", skill["evidence"]])
            sections.append("")
        body = "\n".join(sections).rstrip()
        return f"{self._DATA_MARKER}{serialized}{self._DATA_END}\n{body}\n"

    def _write_records(self, records: list[dict[str, str]]) -> None:
        temporary = self.path.with_suffix(".md.tmp")
        temporary.write_text(self._render(records), encoding="utf-8")
        temporary.replace(self.path)

    def list_skills(self) -> list[dict[str, str]]:
        with self._lock:
            return [
                {
                    "id": item["id"],
                    "title": item["title"],
                    "tool": item["tool"],
                    "when_to_use": item["when_to_use"],
                }
                for item in self._read_records()
            ]

    def read_skill(self, skill_id: str) -> str:
        if not re.fullmatch(r"skill-\d{3}", skill_id):
            raise ValueError("Unknown task skill id")
        with self._lock:
            for skill in self._read_records():
                if skill["id"] == skill_id:
                    sections = self._render([skill]).split(self._DATA_END, 1)[1]
                    return sections.strip()
        raise ValueError("Unknown task skill id")

    def add_skills(self, skills: list[dict[str, Any]]) -> int:
        with self._lock:
            records = self._read_records()
            seen = {
                (item["title"].casefold(), item["tool"].casefold(), item["when_to_use"].casefold())
                for item in records
            }
            next_number = max(
                (int(item["id"].split("-")[1]) for item in records), default=0
            ) + 1
            added = 0
            for skill in skills:
                if len(records) >= self.MAX_SKILLS or next_number > self.MAX_SKILLS:
                    break
                title = self._field(skill, "title")
                tool = self._field(skill, "tool")
                when_to_use = self._field(skill, "when_to_use")
                technique = self._field(skill, "technique")
                evidence = self._field(skill, "evidence")
                confidence = self._field(skill, "confidence") or "inferred"
                if not title or not technique:
                    continue
                fingerprint = (title.casefold(), tool.casefold(), when_to_use.casefold())
                if fingerprint in seen:
                    continue
                records.append(
                    {
                        "id": f"skill-{next_number:03d}",
                        "title": title,
                        "tool": tool,
                        "when_to_use": when_to_use,
                        "technique": technique,
                        "evidence": evidence,
                        "confidence": confidence,
                    }
                )
                seen.add(fingerprint)
                next_number += 1
                added += 1
            if added:
                self._write_records(records)
            return added

    @classmethod
    def _field(cls, skill: dict[str, Any], name: str) -> str:
        value = skill.get(name, "")
        if not isinstance(value, str):
            return ""
        sanitized = str(redact(value))
        for pattern in _SKILL_REDACT_PATTERNS:
            sanitized = pattern.sub("[REDACTED]", sanitized)
        return sanitized.strip()[: cls.MAX_FIELD_CHARS]


async def task_skill_index(
    _args: dict[str, Any], ctx: ToolContext
) -> tuple[str, dict[str, Any]]:
    if ctx.task_skills is None:
        return "No task-local skill store is available", {"skills": []}
    skills = ctx.task_skills.list_skills()
    if not skills:
        return "No interaction-derived skills have been recorded for this task", {"skills": []}
    return json.dumps(skills, ensure_ascii=False, indent=2), {"skills": skills}


async def read_task_skill(
    args: dict[str, Any], ctx: ToolContext
) -> tuple[str, dict[str, Any]]:
    if ctx.task_skills is None:
        raise ValueError("No task-local skill store is available")
    content = ctx.task_skills.read_skill(str(args["skill_id"]))
    return content, {"skill_id": str(args["skill_id"])}


TASK_SKILL_INDEX_SCHEMA = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}

READ_TASK_SKILL_SCHEMA = {
    "type": "object",
    "properties": {"skill_id": {"type": "string", "pattern": "^skill-[0-9]{3}$"}},
    "required": ["skill_id"],
    "additionalProperties": False,
}
