"""Durable checkpoint round-trip tests."""
from __future__ import annotations

from pathlib import Path

from astraea_agent.runtime.checkpoint import TaskCheckpointStore, state_from_dict, state_to_dict
from astraea_agent.state import TaskContract, TaskState


def test_checkpoint_round_trip_preserves_typed_state(tmp_path: Path) -> None:
    state = TaskState(
        session="checkpoint-test",
        workdir="/app",
        instruction="Build a report",
        contract=TaskContract(goal="Build a report", deliverables=["report.md"]),
        archive=[{"role": "user", "content": "Build a report"}],
    )
    requirement = state.add_requirement(
        "Report",
        "The report must contain a calculation.",
        "instruction",
        hard_constraint=True,
    )
    state.add_calculation(
        "Force",
        42.0,
        "kN",
        [1, 1, -2, 0, 0, 0, 0],
        "F = m * a",
        symbol="F",
    )
    state.mark_delivery("/app/report.md", size=12, sha256="abc")
    state.current_phase = "execute"

    payload = state_to_dict(state)
    restored = state_from_dict(payload)

    assert restored.session == state.session
    assert restored.contract.deliverables == ["report.md"]
    assert restored.requirements[requirement.id].statement == requirement.statement
    assert restored.calculations["calc1"].quantity.value == 42.0
    assert restored.deliveries["/app/report.md"].sha256 == "abc"
    assert restored.archive == state.archive

    store = TaskCheckpointStore("checkpoint-test", str(tmp_path))
    try:
        store.save(state, "execute")
        loaded = store.load_latest()
        assert loaded is not None
        assert loaded.current_phase == "execute"
        assert loaded.requirements[requirement.id].hard_constraint is True
        assert store.latest_phase() == "execute"
    finally:
        store.close()

    reopened = TaskCheckpointStore("checkpoint-test", str(tmp_path))
    try:
        loaded_again = reopened.load_latest()
        assert loaded_again is not None
        assert loaded_again.calculations["calc1"].quantity.value == 42.0
    finally:
        reopened.close()
