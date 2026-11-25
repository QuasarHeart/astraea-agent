"""上下文压缩不变量测试。"""

from __future__ import annotations

import pytest

from astraea_agent.config import Settings
from astraea_agent.context import ContextBuilder, estimate_tokens
from astraea_agent.models import ModelProfile
from astraea_agent.runtime import Budget
from astraea_agent.state import TaskContract, TaskState


def _state() -> TaskState:
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="原始指令必须保留",
        contract=TaskContract(goal="原始指令必须保留"),
    )
    state.archive.append({"role": "user", "content": "原始指令必须保留"})
    return state


def test_estimate_tokens_is_positive() -> None:
    assert estimate_tokens([{"role": "user", "content": "hello"}]) >= 1


def test_compaction_preserves_original_instruction_and_tool_pairs() -> None:
    settings = Settings(context_soft_ratio=0.0001, context_emergency_ratio=0.0002)
    builder = ContextBuilder(settings, ModelProfile(max_context_tokens=1000))
    state = _state()
    messages = [{"role": "system", "content": "policy"}]
    messages.extend(state.archive)
    for index in range(20):
        call_id = f"call-{index}"
        messages.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            }
        )
        messages.append({"role": "tool", "tool_call_id": call_id, "content": "x" * 5000})
    compacted = builder.compact(state, messages)
    assert compacted[1]["content"] == "原始指令必须保留"
    call_ids = {call["id"] for message in compacted for call in message.get("tool_calls", [])}
    result_ids = {message["tool_call_id"] for message in compacted if message.get("role") == "tool"}
    assert call_ids == result_ids
    assert state.context_generation == 1


@pytest.mark.asyncio
async def test_budget_uses_monotonic_deadline() -> None:
    budget = Budget(3600)
    assert budget.reserve_sec == 180
    assert 3590 <= budget.remaining_sec <= 3600


def test_estimate_tokens_weights_cjk_heavier_than_ascii() -> None:
    chinese = "工程" * 100
    estimated = estimate_tokens([{"role": "user", "content": chinese}])
    assert estimated >= len(chinese) * 0.9


def test_prompt_summary_preserves_early_hard_constraints() -> None:
    import json

    state = _state()
    for index in range(60):
        state.contract.hard_constraints.append(f"hard-{index}")
    summary = json.loads(state.prompt_summary())
    assert summary["contract"]["hard_constraints"][0] == "hard-0"
    assert len(summary["contract"]["hard_constraints"]) == 60
