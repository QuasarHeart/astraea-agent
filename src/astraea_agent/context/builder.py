"""Stable prompt layering, request projection, and bounded compaction."""

from __future__ import annotations

import copy
import json
from importlib.resources import files
from typing import Any

from ..config import Settings
from ..models import ModelProfile
from ..runtime import Budget
from ..state import TaskState

try:
    import tiktoken  # type: ignore[import-not-found]
except ImportError:
    tiktoken = None


def load_prompt(name: str) -> str:
    return files("astraea_agent.prompts").joinpath(f"{name}.md").read_text(encoding="utf-8")


def _compact_tool_arguments(message: dict[str, Any], limit: int) -> None:
    """Compact overlong tool arguments in historical messages (e.g. write_file).

    The replacement stays a valid JSON object for servers requiring parseable history.
    """
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = function.get("arguments")
        if isinstance(arguments, str) and len(arguments) > limit:
            function["arguments"] = json.dumps(
                {
                    "_compacted": f"Tool arguments compacted; original {len(arguments)} chars",
                    "preview": arguments[: limit // 2],
                },
                ensure_ascii=False,
            )


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    text = "\n".join(
        str(message.get("content") or "")
        + json.dumps(message.get("tool_calls", []), ensure_ascii=False)
        for message in messages
    )
    if tiktoken is not None:
        try:
            return len(tiktoken.get_encoding("cl100k_base").encode(text))
        except Exception:
            pass
    # Weighted estimate without tiktoken: English ~4 chars/token, CJK ~1 char/token.
    # PLE tasks are all in English, so len//4 would systematically underestimate mixed text.
    non_ascii = sum(1 for char in text if ord(char) > 127)
    ascii_len = len(text) - non_ascii
    return max(1, int(ascii_len * 0.25 + non_ascii * 1.0))


# Hermes-style frozen volatile layer: the full task summary is frozen at
# phase boundaries and refreshed only every REFRESH_EVERY builds; between
# refreshes the model receives a compact one-shot delta note instead of a
# full resend. This keeps the prompt prefix cache-stable and avoids
# re-sending the whole state every turn.
REFRESH_EVERY = 8


def _state_counts(state: TaskState) -> dict[str, int]:
    return {
        "requirements": len(state.requirements),
        "constraints": len(state.constraints),
        "deliveries": len(state.deliveries),
        "evidence": len(state.evidence),
        "calculations": len(state.calculations),
        "lessons": len(state.lessons),
    }


def _delta_note(state: TaskState, frozen: dict[str, int]) -> str:
    """One-shot delta since the last frozen full summary, including new lessons.

    Lessons are replayed here (trigger/fix) so recorded experience actually
    re-enters the prompt without a full summary resend.
    """
    current = _state_counts(state)
    parts = []
    for key in current:
        diff = current[key] - frozen.get(key, 0)
        if diff:
            parts.append(f"{key} +{diff}")
    if not parts:
        return "Task state unchanged since the last full summary."
    lines = ["Task state delta since the last full summary: " + ", ".join(parts) + "."]
    new_lessons = state.lessons[frozen.get("lessons", 0) :]
    for lesson in new_lessons:
        lines.append(f"Lesson {lesson.id}: trigger={lesson.trigger} fix={lesson.fix}")
    return "\n".join(lines)


class ContextBuilder:
    def __init__(self, settings: Settings, profile: ModelProfile) -> None:
        self.settings = settings
        self.profile = profile
        self.policy = load_prompt("policy")
        self._frozen_phase: str | None = None
        self._frozen_summary: str | None = None
        self._frozen_counts: dict[str, int] = {}
        self._turns_since_refresh = REFRESH_EVERY

    def build(
        self,
        state: TaskState,
        budget: Budget,
        phase_instruction: str,
    ) -> list[dict[str, Any]]:
        remaining = budget.remaining_sec
        time_note = (
            f"Time remaining: {remaining:.0f} seconds"
            if remaining is not None
            else "Time remaining: unlimited"
        )
        self._turns_since_refresh += 1
        needs_refresh = (
            self._frozen_summary is None
            or phase_instruction != self._frozen_phase
            or self._turns_since_refresh >= REFRESH_EVERY
        )
        if needs_refresh:
            self._frozen_phase = phase_instruction
            self._frozen_summary = state.prompt_summary()
            self._frozen_counts = _state_counts(state)
            self._turns_since_refresh = 0
            state_block = f"Task state:\n{self._frozen_summary}"
        else:
            state_block = _delta_note(state, self._frozen_counts)
        reminder = "\n\n".join(
            [
                f"Current phase instruction:\n{phase_instruction}",
                state_block,
                time_note,
            ]
        )
        messages = [
            {"role": "system", "content": self.policy},
            *copy.deepcopy(state.archive),
            {"role": "user", "content": reminder},
        ]
        return self.compact(state, messages)

    def compact(self, state: TaskState, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        tokens = estimate_tokens(messages)
        soft_limit = int(self.profile.max_context_tokens * self.settings.context_soft_ratio)
        if tokens <= soft_limit:
            return messages

        protected = set(range(max(0, len(messages) - 12), len(messages)))
        protected.update({0, 1})
        compacted = copy.deepcopy(messages)
        for index, message in enumerate(compacted):
            if index in protected or message.get("role") not in {"tool", "assistant", "user"}:
                continue
            _compact_tool_arguments(message, 1800)
            content = message.get("content")
            if isinstance(content, str) and len(content) > 1800:
                if message["role"] == "tool":
                    message["content"] = (
                        f"[Historical tool results compacted]\n{content[:1400]}\n...[truncated]"
                    )
                else:
                    message["content"] = (
                        f"[Historical process compacted]\n{content[:1400]}\n...[truncated]"
                    )

        emergency_limit = int(
            self.profile.max_context_tokens * self.settings.context_emergency_ratio
        )
        if estimate_tokens(compacted) > emergency_limit:
            for index, message in enumerate(compacted):
                if index in protected:
                    continue
                _compact_tool_arguments(message, 600)
                content = message.get("content")
                if isinstance(content, str) and len(content) > 600:
                    message["content"] = content[:500] + "\n...[emergency truncation]"

        state.context_generation += 1
        return compacted
