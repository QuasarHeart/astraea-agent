"""Generic constraint ledger and requirement verification tests."""
from __future__ import annotations

import json

from astraea_agent.runtime import ConstraintLedger
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.verification import DeterministicVerifier


def _state() -> TaskState:
    state = TaskState(
        session="ledger",
        workdir="/app",
        instruction="task",
        contract=TaskContract(goal="task"),
    )
    state.add_requirement(
        "Required output",
        "The output must exist",
        "/app/task.md",
        status="active",
        hard_constraint=True,
        acceptance_test="File exists",
        item_id="R1",
    )
    return state


def test_requirement_verification_requires_real_evidence() -> None:
    state = _state()
    ledger = ConstraintLedger(state)
    assert ledger.pending()[0].id == "R1"
    assert any(
        issue.code == "constraint_evidence_missing"
        for issue in DeterministicVerifier().run(state, final=True)
    )

    evidence = state.add_evidence("file", "/app/output.txt", "Output exists")
    state.set_requirement_verification("R1", "unknown", [evidence.id], "not checked")
    assert any(
        issue.code == "constraint_unverified"
        for issue in DeterministicVerifier().run(state, final=True)
    )

    state.set_requirement_verification("R1", "satisfied", [], "claimed")
    assert any(
        issue.code == "constraint_evidence_missing"
        for issue in DeterministicVerifier().run(state, final=True)
    )

    state.set_requirement_verification("R1", "satisfied", [evidence.id], "checked")
    assert ledger.all_resolved()
    assert ledger.summary().satisfied == 1
    assert ledger.blockers() == []


def test_stale_evidence_cannot_satisfy_a_requirement() -> None:
    state = _state()
    evidence = state.add_evidence("file", "/app/output.txt", "Output exists")
    state.set_requirement_verification("R1", "satisfied", [evidence.id], "checked")
    assert ConstraintLedger(state).all_resolved()

    evidence.metadata["stale_after_write"] = True

    assert not ConstraintLedger(state).all_resolved()
    assert ConstraintLedger(state).blockers()
    assert any(
        issue.code == "constraint_evidence_missing"
        for issue in DeterministicVerifier().run(state, final=True)
    )


def test_unhashed_file_evidence_binds_once_then_invalidates_on_change() -> None:
    state = _state()
    evidence = state.add_evidence("file", "/app/output.txt", "Output exists")
    state.set_requirement_verification("R1", "satisfied", [evidence.id], "checked")

    state.mark_delivery("/app/output.txt", size=1, sha256="first")

    assert evidence.sha256 == "first"
    assert not evidence.metadata.get("stale_after_write")
    assert ConstraintLedger(state).all_resolved()

    state.mark_delivery("/app/output.txt", size=1, sha256="second")

    assert evidence.metadata["stale_after_write"] is True
    assert not ConstraintLedger(state).all_resolved()


def test_violated_requirement_blocks_package() -> None:
    state = _state()
    evidence = state.add_evidence("file", "/app/output.txt", "Output is invalid")
    state.set_requirement_verification("R1", "violated", [evidence.id], "invalid")
    assert any(
        issue.code == "constraint_violated"
        for issue in DeterministicVerifier().run(state, final=True)
    )
    assert ConstraintLedger(state).blockers()


def test_verifier_findings_update_requirement_ledger() -> None:
    state = _state()
    report = json.dumps(
        {
            "verdict": "PASS",
            "summary": "checked",
            "findings": [
                {
                    "severity": "verified",
                    "path": "/app/output.txt",
                    "requirement_id": "R1",
                    "detail": "The required output exists and parses.",
                }
            ],
        }
    )
    updated = ConstraintLedger(state).apply_verifier_report(report)
    requirement = state.requirements["R1"]
    assert updated == 1
    assert requirement.verification_status == "satisfied"
    assert requirement.evidence_ids
    assert requirement.evidence_ids[0] in state.evidence
    assert state.constraints["c1"].requirement_id == "R1"
