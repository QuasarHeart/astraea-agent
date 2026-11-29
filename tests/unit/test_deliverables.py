"""Generic deliverable normalization and classification tests."""
from __future__ import annotations

from astraea_agent.deliverables import (
    delivery_path_candidates,
    delivery_spec_parts,
    is_contract_delivery,
    is_explicit_contract_delivery,
)
from astraea_agent.runtime import WorkspaceSnapshot
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState


def test_delivery_spec_separates_path_from_description() -> None:
    assert delivery_spec_parts("output/report.md — final engineering report") == (
        "output/report.md",
        "final engineering report",
    )
    assert delivery_spec_parts({"path": "model.ifc", "description": "IFC model"}) == (
        "model.ifc",
        "IFC model",
    )


def test_contract_update_normalizes_deliverable_specs() -> None:
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="task",
        contract=TaskContract(goal="task"),
    )
    state.apply_update(
        {
            "contract": {
                "deliverables": [
                    "submission/model.ifc — raw model",
                    {"path": "output/report.md", "description": "report"},
                ]
            }
        }
    )
    assert state.contract.deliverables == ["submission/model.ifc", "output/report.md"]
    assert state.contract.delivery_descriptions == {
        "submission/model.ifc": "raw model",
        "output/report.md": "report",
    }
    assert state.is_graded_delivery("/app/submission/model.ifc")
    assert not state.is_graded_delivery("/app/scripts/helper.py")


def test_delivery_candidates_use_workdir_and_workspace_tree() -> None:
    policy = RemotePathPolicy("/app")
    snapshot = WorkspaceSnapshot(
        workdir="/app",
        real_workdir="/app",
        writable_roots=["/app/output"],
        tree_lines=["/app/output/nested/report.md\t10"],
    )
    candidates = delivery_path_candidates(
        "report.md",
        workdir="/app",
        snapshot=snapshot,
        normalize=policy.normalize,
    )
    assert candidates[0] == "/app/report.md"
    assert "/app/output/nested/report.md" in candidates


def test_empty_contract_keeps_legacy_delivery_grading() -> None:
    contract = TaskContract(goal="task")
    assert is_contract_delivery("/app/anything.txt", contract, "/app")


def test_explicit_contract_delivery_rejects_empty_contract_and_probe_paths() -> None:
    contract = TaskContract(goal="task", deliverables=["output/report.md"])
    policy = RemotePathPolicy("/app")

    assert is_explicit_contract_delivery(
        "/app/output/report.md",
        contract,
        workdir="/app",
        normalize=policy.normalize,
    )
    assert not is_explicit_contract_delivery(
        "/app/output/_probe.txt",
        contract,
        workdir="/app",
        normalize=policy.normalize,
    )
    assert not is_explicit_contract_delivery(
        "/app/anything.txt",
        TaskContract(goal="task"),
        workdir="/app",
        normalize=policy.normalize,
    )


def test_explicit_contract_delivery_accepts_mount_aliases() -> None:
    contract = TaskContract(goal="task", deliverables=["/filesystem/report.md"])
    snapshot = WorkspaceSnapshot(
        workdir="/app",
        real_workdir="/app",
        mount_aliases={"/filesystem": "/app/files"},
    )
    policy = RemotePathPolicy("/app")

    assert is_explicit_contract_delivery(
        "/app/files/report.md",
        contract,
        workdir="/app",
        snapshot=snapshot,
        normalize=policy.normalize,
    )
