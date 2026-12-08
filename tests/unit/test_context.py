"""上下文压缩不变量测试。"""

from __future__ import annotations

import copy
import json

import pytest

from astraea_agent.config import Settings
from astraea_agent.context import (
    ContextBudgetExceeded,
    ContextBuilder,
    estimate_request_tokens,
    estimate_tokens,
)
from astraea_agent.contracts import ModelTurn
from astraea_agent.models import ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.runtime.checkpoint import state_from_dict, state_to_dict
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


def _round(call_id: str, content: str) -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": "run_command", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "name": "run_command", "content": content},
    ]


class SummaryGateway:
    """Minimal gateway double for the tool-free context handoff call."""

    def __init__(self, turns: list[ModelTurn]) -> None:
        self.turns = list(turns)
        self.requests: list[list[dict]] = []
        self.observer = Observer()
        self.profile = ModelProfile(max_context_tokens=50_000, max_output_tokens=1000)

    async def call(self, messages, tools, budget, **kwargs):  # type: ignore[no-untyped-def]
        self.requests.append(messages)
        return self.turns.pop(0)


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


def test_request_estimate_includes_tool_schemas_and_image_allowance() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "inspect"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,AAAA"},
                },
            ],
        }
    ]
    plain = estimate_request_tokens(messages)
    tool_schema = {
        "type": "function",
        "function": {
            "name": "write_file",
            "parameters": {
                "type": "object",
                "properties": {"content": {"type": "string"}},
            },
        },
    }
    with_tools = estimate_request_tokens(messages, [tool_schema])
    assert plain >= 2048
    assert with_tools > plain


def test_compaction_preserves_recent_rounds_under_hard_pressure() -> None:
    settings = Settings(
        context_soft_ratio=0.1,
        context_emergency_ratio=0.9,
        context_target_ratio=0.05,
    )
    builder = ContextBuilder(settings, ModelProfile(max_context_tokens=4000, max_output_tokens=200))
    state = _state()
    messages = [
        {"role": "system", "content": "policy"},
        {"role": "user", "content": "原始指令必须保留"},
    ]
    for index in range(12):
        call_id = f"task-a-{index}"
        messages.extend(
            [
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
                },
                {"role": "tool", "tool_call_id": call_id, "content": "evidence " * 900},
            ]
        )
    compacted = builder.compact(state, messages, persist_task_archive=True)
    assert compacted[1]["content"] == "原始指令必须保留"
    rendered = json.dumps(compacted, ensure_ascii=False)
    assert "task-a-11" in rendered
    assert not any("Task state:" in str(message.get("content")) for message in compacted)
    call_ids = {call["id"] for message in compacted for call in message.get("tool_calls", [])}
    result_ids = {message["tool_call_id"] for message in compacted if message.get("role") == "tool"}
    assert call_ids == result_ids
    assert state.archive[0]["content"] == "原始指令必须保留"
    assert len(state.archive) < len(messages)


def test_compaction_refuses_immutable_prompt_above_hard_budget() -> None:
    builder = ContextBuilder(
        Settings(context_soft_ratio=0.5, context_emergency_ratio=0.9, context_target_ratio=0.2),
        ModelProfile(max_context_tokens=100, max_output_tokens=20),
    )
    state = _state()
    messages = [
        {"role": "system", "content": "policy " * 100},
        {"role": "user", "content": state.instruction},
    ]
    with pytest.raises(ContextBudgetExceeded):
        builder.compact(state, messages)


@pytest.mark.asyncio
async def test_build_does_not_replace_full_task_archive() -> None:
    settings = Settings(context_soft_ratio=0.0001, context_emergency_ratio=0.0002)
    builder = ContextBuilder(settings, ModelProfile(max_context_tokens=1000))
    state = _state()
    for index in range(8):
        state.archive.extend(
            [
                {"role": "assistant", "content": f"step {index}"},
                {"role": "user", "content": f"result {index}"},
            ]
        )
    before = copy.deepcopy(state.archive)

    builder.build(state, Budget(60), "Execute", tools=[])

    assert state.archive == before


def test_prompt_summary_preserves_early_hard_constraints() -> None:
    state = _state()
    for index in range(60):
        state.contract.hard_constraints.append(f"hard-{index}")
    summary = json.loads(state.prompt_summary())
    assert summary["contract"]["hard_constraints"][0] == "hard-0"
    assert len(summary["contract"]["hard_constraints"]) == 60


def test_compaction_protects_twenty_recent_interaction_rounds() -> None:
    settings = Settings(
        context_soft_ratio=0.1,
        context_emergency_ratio=0.9,
        context_target_ratio=0.05,
        context_protect_recent_rounds=20,
    )
    builder = ContextBuilder(settings, ModelProfile(max_context_tokens=100_000))
    state = _state()
    messages = [{"role": "system", "content": "policy"}, *state.archive]
    for index in range(25):
        messages.extend(_round(f"round-{index}", "result " * 400))

    compacted = builder.compact(state, messages)
    rendered = json.dumps(compacted, ensure_ascii=False)

    assert "round-4" not in rendered
    for index in range(5, 25):
        assert f"round-{index}" in rendered
    assert any("Task state:" in str(message.get("content")) for message in compacted)
    call_ids = {call["id"] for message in compacted for call in message.get("tool_calls", [])}
    result_ids = {message["tool_call_id"] for message in compacted if message.get("role") == "tool"}
    assert call_ids == result_ids


@pytest.mark.asyncio
async def test_model_handoff_is_cached_and_updated_incrementally() -> None:
    settings = Settings(
        context_soft_ratio=0.01,
        context_emergency_ratio=0.9,
        context_target_ratio=0.005,
        context_protect_recent_rounds=2,
    )
    state = _state()
    for index in range(5):
        state.archive.extend(_round(f"round-{index}", "result " * 500))
    gateway = SummaryGateway(
        [
            ModelTurn(text="## Objective\nContinue the task.", finish_reason="stop"),
            ModelTurn(text="## Objective\nContinue with round five.", finish_reason="stop"),
        ]
    )
    builder = ContextBuilder(settings, gateway.profile, summary_gateway=gateway)
    budget = Budget(None)

    first = await builder.build_async(state, budget, "Execute", tools=[])
    assert len(gateway.requests) == 1
    assert state.context_summary == "## Objective\nContinue the task."
    assert state.context_summary_covered_messages > 1
    assert "Model handoff summary" in json.dumps(first, ensure_ascii=False)
    assert "round-0" not in json.dumps(first, ensure_ascii=False)
    assert "round-3" in json.dumps(first, ensure_ascii=False)
    assert "round-4" in json.dumps(first, ensure_ascii=False)

    await builder.build_async(state, budget, "Execute", tools=[])
    assert len(gateway.requests) == 1

    state.archive.extend(_round("round-5", "result " * 500))
    await builder.build_async(state, budget, "Execute", tools=[])
    assert len(gateway.requests) == 2
    assert "Previous handoff summary" in gateway.requests[1][1]["content"]
    assert state.context_summary_generation == 2


@pytest.mark.asyncio
async def test_model_handoff_failure_uses_state_checkpoint_and_cooldown() -> None:
    settings = Settings(
        context_soft_ratio=0.01,
        context_emergency_ratio=0.9,
        context_target_ratio=0.005,
        context_protect_recent_rounds=2,
    )
    state = _state()
    for index in range(5):
        state.archive.extend(_round(f"round-{index}", "result " * 500))
    gateway = SummaryGateway([ModelTurn(finish_reason="transport_timeout")])
    builder = ContextBuilder(settings, gateway.profile, summary_gateway=gateway)
    budget = Budget(None)

    compacted = await builder.build_async(state, budget, "Execute", tools=[])
    rendered = json.dumps(compacted, ensure_ascii=False)
    assert "Task state:" in rendered
    assert "Model handoff summary" not in rendered
    assert state.context_summary == ""
    assert state.context_summary_failures == 1
    assert state.context_summary_retry_after > 0

    await builder.build_async(state, budget, "Execute", tools=[])
    assert len(gateway.requests) == 1


def test_context_summary_state_round_trips_through_checkpoint() -> None:
    state = _state()
    state.context_summary = "handoff"
    state.context_summary_anchors = "anchors"
    state.context_summary_user_messages = "users"
    state.context_summary_covered_messages = 7
    state.context_summary_fingerprint = "fingerprint"
    state.context_summary_generation = 3

    restored = state_from_dict(state_to_dict(state))

    assert restored.context_summary == "handoff"
    assert restored.context_summary_anchors == "anchors"
    assert restored.context_summary_user_messages == "users"
    assert restored.context_summary_covered_messages == 7
    assert restored.context_summary_fingerprint == "fingerprint"
    assert restored.context_summary_generation == 3
