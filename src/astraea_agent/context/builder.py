"""稳定提示分层、请求投影和有界压缩。"""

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
    return max(1, len(text) // 4)


class ContextBuilder:
    def __init__(self, settings: Settings, profile: ModelProfile) -> None:
        self.settings = settings
        self.profile = profile
        self.policy = load_prompt("policy")

    def build(
        self,
        state: TaskState,
        budget: Budget,
        phase_instruction: str,
    ) -> list[dict[str, Any]]:
        remaining = budget.remaining_sec
        reminder = (
            f"当前阶段指令：\n{phase_instruction}\n\n"
            f"任务状态：\n{state.prompt_summary()}\n\n"
            f"剩余时间：{remaining:.0f} 秒" if remaining is not None else phase_instruction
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
            content = message.get("content")
            if isinstance(content, str) and len(content) > 1800:
                if message["role"] == "tool":
                    message["content"] = f"[历史工具结果已压缩]\n{content[:1400]}\n...[截断]"
                else:
                    message["content"] = f"[历史过程已压缩]\n{content[:1400]}\n...[截断]"

        emergency_limit = int(
            self.profile.max_context_tokens * self.settings.context_emergency_ratio
        )
        if estimate_tokens(compacted) > emergency_limit:
            for index, message in enumerate(compacted):
                if index in protected:
                    continue
                content = message.get("content")
                if isinstance(content, str) and len(content) > 600:
                    message["content"] = content[:500] + "\n...[紧急截断]"

        state.context_generation += 1
        return compacted
