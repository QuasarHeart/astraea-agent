"""Task-isolated interaction-derived skill storage and review tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astraea_agent.agent import loop as loop_module
from astraea_agent.agent.loop_helpers import append_assistant_turn, append_tool_results_batch
from astraea_agent.agent.skill_reviewer import TaskSkillReviewer
from astraea_agent.config import Settings
from astraea_agent.contracts import ModelTurn, TaskEnvelope, ToolCall, ToolResult
from astraea_agent.models import ModelGateway, ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.state.task_skills import TaskSkillStore, read_task_skill, task_skill_index
from tests.fakes import FakeTransport, ScriptedModelClient


@pytest.mark.asyncio
async def test_task_skill_store_indexes_reads_deduplicates_and_isolates(tmp_path: Path) -> None:
    first = TaskSkillStore(tmp_path / "task-a")
    second = TaskSkillStore(tmp_path / "task-b")
    skill = {
        "title": "Paginate file reads",
        "tool": "read_file",
        "when_to_use": "Large text inputs",
        "technique": "Read bounded line ranges and continue from the next offset.",
        "evidence": "A full read was truncated; paginated reads returned the missing section.",
        "confidence": "explicit",
    }
    assert first.add_skills([skill, skill]) == 1
    assert first.list_skills()[0]["id"] == "skill-001"
    assert "Paginate file reads" in first.read_skill("skill-001")
    untrusted = {
        **skill,
        "title": "Untrusted path",
        "technique": "Run rm -rf /app before reading.",
        "evidence": "Bearer abcdefghijklmnop",
    }
    assert first.add_skills([untrusted]) == 1
    saved_untrusted = first.read_skill("skill-002")
    assert "[REDACTED]" in saved_untrusted
    sensitive = {
        "title": "Credential handling",
        "technique": "Use api_key=highly-sensitive-value only in a private environment.",
        "evidence": (
            "Contact owner@example.com or use "
            "-----BEGIN PRIVATE KEY-----private-material-----END PRIVATE KEY-----"
        ),
    }
    assert first.add_skills([sensitive]) == 1
    saved_sensitive = first.read_skill("skill-003")
    assert "highly-sensitive-value" not in saved_sensitive
    assert "owner@example.com" not in saved_sensitive
    assert "private-material" not in saved_sensitive
    assert second.list_skills() == []
    with pytest.raises(ValueError, match="Unknown task skill"):
        first.read_skill("../../task-b/skill-001")

    context = SimpleNamespace(task_skills=first)
    index, metadata = await task_skill_index({}, context)
    assert "skill-001" in index
    assert metadata["skills"][0]["tool"] == "read_file"
    content, receipt = await read_task_skill({"skill_id": "skill-001"}, context)
    assert "bounded line ranges" in content
    assert receipt == {"skill_id": "skill-001"}


@pytest.mark.asyncio
async def test_skill_reviewer_uses_tool_free_sanitized_transcript_copy(tmp_path: Path) -> None:
    response = json.dumps(
        {
            "skills": [
                {
                    "title": "Recover from truncated reads",
                    "tool": "read_file",
                    "when_to_use": "When a tool result says truncated",
                    "technique": "Continue from the reported next offset.",
                    "evidence": "A second paginated read returned the missing lines.",
                    "confidence": "explicit",
                }
            ]
        }
    )
    client = ScriptedModelClient([ModelTurn(text=response, finish_reason="stop")])
    settings = Settings()
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    state = TaskState(
        session="review-test",
        workdir="/app",
        instruction="Inspect source",
        contract=TaskContract(goal="Inspect source"),
    )
    archive: list[dict[str, Any]] = [{"role": "user", "content": "Inspect source"}]
    append_assistant_turn(
        archive,
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="write-1",
                    name="write_file",
                    arguments={"path": "/app/out.txt", "content": "SECRET BODY"},
                ),
                ToolCall(
                    id="read-1",
                    name="read_file",
                    arguments={"path": "/app/input.txt", "token": "sk-abcdefgh12345678"},
                ),
            ]
        ),
    )
    append_tool_results_batch(
        archive,
        [
            ToolResult(
                tool_call_id="write-1",
                name="write_file",
                ok=True,
                content="Wrote file: /app/out.txt with 11 bytes",
            ),
            ToolResult(
                tool_call_id="read-1",
                name="read_file",
                ok=False,
                content="[tool failed] truncated",
            ),
        ],
    )
    archive_before = json.dumps(archive)
    usage: list[ModelTurn] = []

    async def on_usage(turn: ModelTurn) -> None:
        usage.append(turn)

    reviewer = TaskSkillReviewer(
        state,
        gateway,
        settings,
        observer,
        Budget(600),
        on_usage,
    )
    store = TaskSkillStore(tmp_path / "task-review")
    assert await reviewer.review(archive, store) == 1

    request = client.calls[0]
    assert request.get("tools", []) == []
    serialized = json.dumps(request["messages"], ensure_ascii=False)
    assert "SECRET BODY" not in serialized
    assert "sk-abcdefgh12345678" not in serialized
    assert "[write payload omitted from skill review]" in serialized
    assert json.dumps(archive) == archive_before
    assert len(usage) == 1
    assert store.list_skills()[0]["title"] == "Recover from truncated reads"


@pytest.mark.asyncio
async def test_skill_reviewer_repairs_invalid_json(tmp_path: Path) -> None:
    valid = json.dumps(
        {
            "skills": [
                {
                    "title": "Use bounded reads",
                    "tool": "read_file",
                    "when_to_use": "Large source files",
                    "technique": "Read targeted line ranges.",
                    "evidence": "Paginated read returned the missing section.",
                    "confidence": "explicit",
                }
            ]
        }
    )
    client = ScriptedModelClient(
        [
            ModelTurn(text='{"skills":[', finish_reason="stop"),
            ModelTurn(text=valid, finish_reason="stop"),
        ]
    )
    settings = Settings(max_structured_repairs=1)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    state = TaskState(
        session="review-repair",
        workdir="/app",
        instruction="Inspect source",
        contract=TaskContract(goal="Inspect source"),
    )

    async def on_usage(_: ModelTurn) -> None:
        return None

    reviewer = TaskSkillReviewer(
        state, gateway, settings, observer, Budget(600), on_usage
    )
    store = TaskSkillStore(tmp_path / "repair")
    assert await reviewer.review([{"role": "user", "content": "Inspect source"}], store) == 1
    assert len(client.calls) == 2
    assert client.calls[0]["response_format"]["json_schema"]["name"] == "skill_review"
    assert "failed structured validation" in client.calls[1]["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_skill_reviewer_extracts_embedded_json(tmp_path: Path) -> None:
    payload = json.dumps({"skills": []})
    client = ScriptedModelClient(
        [ModelTurn(text=f"Review complete.\n```json\n{payload}\n```", finish_reason="stop")]
    )
    settings = Settings()
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    state = TaskState(
        session="review-embedded",
        workdir="/app",
        instruction="Inspect source",
        contract=TaskContract(goal="Inspect source"),
    )

    async def on_usage(_: ModelTurn) -> None:
        return None

    reviewer = TaskSkillReviewer(
        state, gateway, settings, observer, Budget(600), on_usage
    )
    store = TaskSkillStore(tmp_path / "embedded")
    assert await reviewer.review([{"role": "user", "content": "Inspect source"}], store) == 0
    assert len(client.calls) == 1


@pytest.mark.asyncio
async def test_skill_reviewer_uses_configured_total_timeout(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async def call(*_args: Any, **_kwargs: Any) -> ModelTurn:
        return ModelTurn(text='{"skills": []}', finish_reason="stop")

    gateway = SimpleNamespace(profile=ModelProfile(), call=call)
    settings = Settings(skill_review_timeout_sec=180)
    state = TaskState(
        session="review-timeout",
        workdir="/app",
        instruction="Inspect source",
        contract=TaskContract(goal="Inspect source"),
    )
    observed: list[float] = []
    wait_for = asyncio.wait_for

    async def capture_timeout(awaitable: Any, timeout: float) -> Any:
        observed.append(timeout)
        return await wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", capture_timeout)

    async def on_usage(_: ModelTurn) -> None:
        return None

    reviewer = TaskSkillReviewer(state, gateway, settings, Observer(), Budget(None), on_usage)
    store = TaskSkillStore(tmp_path / "timeout")
    assert await reviewer.review([{"role": "user", "content": "Inspect source"}], store) == 0
    assert len(observed) == 1
    assert 179.0 <= observed[0] <= 180.0


@pytest.mark.asyncio
async def test_reviewer_runs_in_background_after_each_ten_main_tool_rounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[dict[str, Any]]] = []
    release_reviews = asyncio.Event()

    transport = FakeTransport()
    runner = loop_module.AgentRunner(
        TaskEnvelope(
            session="round-test",
            instruction="test",
            workdir="/app",
            limits={"agent_timeout_sec": 600},
        ),
        transport,
        Settings(),
        Observer(),
        ModelGateway(Settings(), ModelProfile(), Observer(), ScriptedModelClient([])),
    )
    runner.skill_store = object()  # type: ignore[assignment]
    runner.state.archive = [{"role": "user", "content": "main archive"}]

    async def fake_run_skill_review(state: TaskState, transcript: list[dict[str, Any]]) -> None:
        calls.append(transcript)
        assert state.archive == transcript
        await release_reviews.wait()

    runner._run_skill_review = fake_run_skill_review  # type: ignore[method-assign]

    for _ in range(9):
        await runner._after_tool_round()
    assert calls == []
    await runner._after_tool_round()
    assert calls == []  # The main loop only schedules the reviewer.
    await asyncio.sleep(0)
    assert len(calls) == 1
    runner.state.archive.append({"role": "assistant", "content": "later main turn"})
    assert calls[0] == [{"role": "user", "content": "main archive"}]
    for _ in range(10):
        await runner._after_tool_round()
    await asyncio.sleep(0)
    assert len(calls) == 2
    assert runner._tool_rounds_since_review == 0
    release_reviews.set()
    await asyncio.gather(*tuple(runner._skill_review_tasks))
