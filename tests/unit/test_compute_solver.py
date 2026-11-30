"""Code-first execution and constraint solver regression tests."""
from __future__ import annotations

import asyncio
import json
import shlex
import subprocess
import sys
from typing import Any

import pytest

from astraea_agent.agent.loop import AgentRunner
from astraea_agent.config import Settings
from astraea_agent.contracts import ModelTurn, TaskEnvelope, ToolCall
from astraea_agent.mcp import MCPClient
from astraea_agent.models import ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget, pareto_candidates
from astraea_agent.runtime.checkpoint import state_from_dict, state_to_dict
from astraea_agent.runtime.solver import problem_from_payload
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import SolverCandidate, TaskContract, TaskState
from astraea_agent.structured import strictify_tool_schema
from astraea_agent.tools import ToolContext, ToolExecutor
from astraea_agent.tools.catalog import build_registry
from astraea_agent.tools.compute import RUN_PYTHON_SCHEMA, run_python
from astraea_agent.tools.solver import SOLVE_CONSTRAINTS_SCHEMA, solve_constraints
from tests.fakes import FakeTransport


class ComputeTransport(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.exec_timeouts: list[float] = []

    async def request(
        self, payload: dict[str, Any], timeout_sec: float | None = None
    ) -> dict[str, Any]:
        if payload.get("type") == "exec":
            command = str(payload.get("command", ""))
            parts = shlex.split(command)
            if len(parts) == 2 and parts[0] == "python3" and parts[1].startswith(
                "/tmp/astraea_compute/"
            ):
                self.exec_timeouts.append(float(payload.get("timeout_sec") or 0))
                script = self.files[parts[1]].decode("utf-8")
                result = subprocess.run(
                    [sys.executable, "-c", script],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                return {
                    "exit_code": result.returncode,
                    "output": result.stdout + result.stderr,
                    "truncated": False,
                    "timed_out": False,
                }
        return await super().request(payload, timeout_sec)


class UnavailableSolverTransport(FakeTransport):
    async def request(
        self, payload: dict[str, Any], timeout_sec: float | None = None
    ) -> dict[str, Any]:
        if payload.get("type") == "exec":
            return {
                "exit_code": 0,
                "output": json.dumps(
                    {
                        "status": "unavailable",
                        "solver": "milp",
                        "required_module": "scipy",
                    }
                ),
                "truncated": False,
                "timed_out": False,
            }
        return await super().request(payload, timeout_sec)


def _context(
    *,
    settings: Settings | None = None,
    transport: FakeTransport | None = None,
    observer: Observer | None = None,
) -> ToolContext:
    transport = transport or ComputeTransport()
    observer = observer or Observer()
    state = TaskState(
        session="compute-test",
        workdir="/app",
        instruction="Compute a verified design",
        contract=TaskContract(goal="Compute a verified design"),
        archive=[{"role": "user", "content": "original instruction"}],
    )
    return ToolContext(
        transport=transport,
        state=state,
        budget=Budget(600),
        settings=settings or Settings(),
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=2,
        max_output_bytes=100_000,
    )


def _problem() -> dict[str, Any]:
    return {
        "variables": [
            {"name": "x", "kind": "continuous", "lower_bound": 0, "upper_bound": 10},
            {"name": "y", "kind": "continuous", "lower_bound": 0, "upper_bound": 10},
        ],
        "constraints": [{"id": "c1", "expression": "x + y <= 10", "hard": True}],
        "objective": {"expression": "x + 2*y", "sense": "minimize"},
        "solver": "auto",
        "max_candidates": 3,
    }


def test_compute_tool_schemas_are_flat_and_strict_compatible() -> None:
    registry = build_registry()
    assert registry.get("run_python").mode == "write"
    assert registry.get("solve_constraints").mode == "write"
    assert strictify_tool_schema(RUN_PYTHON_SCHEMA) is not None
    assert strictify_tool_schema(SOLVE_CONSTRAINTS_SCHEMA) is not None


@pytest.mark.asyncio
async def test_run_python_returns_compact_json_and_keeps_full_audit(
    tmp_path,
) -> None:
    observer = Observer(audit_enabled=True, audit_path=tmp_path / "audit.jsonl")
    ctx = _context(settings=Settings(max_compute_output_chars=1000), observer=observer)
    script = (
        "print('x' * 5000)\n"
        "import json\n"
        "print(json.dumps({'answer': 42, 'checks': ['parse', 'units']}))\n"
    )

    content, metadata = await run_python({"script": script, "timeout_sec": 1}, ctx)

    envelope = json.loads(content)
    assert envelope["ok"] is True
    assert envelope["result"] == {"answer": 42, "checks": ["parse", "units"]}
    assert len(envelope["output_tail"]) <= 1000
    assert metadata["output_chars"] > 5000
    assert metadata["output_truncated"] is True
    assert metadata["script_path"].startswith("/tmp/astraea_compute/")
    observer.close()
    records = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    execution = next(record for record in records if record["event"] == "compute.execution")
    assert "xxxxx" in execution["data"]["raw_output"]
    assert ctx.transport.exec_timeouts == [1]


@pytest.mark.asyncio
async def test_run_python_timeout_is_clamped_and_read_cache_is_invalidated() -> None:
    from astraea_agent.tools.registry import CachedRead

    ctx = _context()
    ctx.read_cache.put("read", CachedRead("/app/input.txt", "cached", {}))

    await run_python({"script": "print('{\"ok\": true}')", "timeout_sec": 999}, ctx)

    assert ctx.transport.exec_timeouts == [2]
    assert ctx.read_cache.get("read") is None


@pytest.mark.asyncio
async def test_run_python_failure_is_not_reported_as_tool_success() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)

    result = await executor.execute(
        ToolCall(
            id="failed-python",
            name="run_python",
            arguments={"script": "raise RuntimeError('boom')"},
        ),
        ctx,
    )

    assert result.ok is False
    assert result.metadata["exit_code"] != 0
    envelope = json.loads(result.content)
    assert envelope["ok"] is False
    assert "boom" in envelope["output_tail"]


@pytest.mark.asyncio
async def test_solve_constraints_archives_candidates_without_losing_state() -> None:
    ctx = _context()
    requirement = ctx.state.add_requirement(
        "Feasible design",
        "x and y must satisfy the recorded constraint",
        "instruction",
        hard_constraint=True,
    )
    existing_evidence = ctx.state.add_evidence(
        "instruction", "task", "Original requirement evidence"
    )
    archive_before = list(ctx.state.archive)

    content, metadata = await solve_constraints(_problem(), ctx)

    response = json.loads(content)
    assert response["ok"] is True
    assert response["result"]["status"] == "ok"
    assert response["result"]["candidate_ids"]
    assert response["result"]["pareto_candidate_ids"]
    assert response["result"]["evidence_id"]
    assert metadata["candidate_count"] >= 1
    assert ctx.state.solver_candidates[0].feasible is True
    assert ctx.state.solver_candidates[0].constraint_status == {"c1": True}
    assert ctx.state.requirements[requirement.id].statement.startswith("x and y")
    assert existing_evidence.id in ctx.state.evidence
    assert ctx.state.archive == archive_before

    restored = state_from_dict(state_to_dict(ctx.state))
    assert restored.solver_candidates == ctx.state.solver_candidates
    assert restored.archive == archive_before


@pytest.mark.asyncio
async def test_solve_constraints_reports_missing_task_package_without_fake_score() -> None:
    ctx = _context(transport=UnavailableSolverTransport())

    content, metadata = await solve_constraints(_problem(), ctx)

    result = json.loads(content)["result"]
    assert result["status"] == "unavailable"
    assert result["required_module"] == "scipy"
    assert metadata["solver_status"] == "unavailable"
    assert ctx.state.solver_candidates == []


@pytest.mark.asyncio
async def test_solve_constraints_returns_conflict_ids_for_infeasible_linear_model() -> None:
    ctx = _context()
    payload = {
        "variables": [
            {"name": "x", "kind": "continuous", "lower_bound": 0, "upper_bound": 10}
        ],
        "constraints": [
            {"id": "c1", "expression": "x >= 5", "hard": True},
            {"id": "c2", "expression": "x <= 4", "hard": True},
        ],
        "objective": {"expression": "x", "sense": "minimize"},
        "solver": "linprog",
    }

    content, metadata = await solve_constraints(payload, ctx)

    result = json.loads(content)["result"]
    assert result["status"] == "infeasible"
    assert set(result["conflict_constraint_ids"]) == {"c1", "c2"}
    assert result["evidence_id"]
    assert metadata["solver_status"] == "infeasible"
    assert ctx.state.solver_candidates == []


def test_constraint_ir_rejects_nonlinear_milp_and_duplicate_names() -> None:
    payload = _problem()
    payload["variables"][1]["name"] = "x"
    with pytest.raises(ValueError, match="duplicate variable"):
        problem_from_payload(payload)

    payload = _problem()
    payload["constraints"][0]["expression"] = "x * y <= 10"
    problem = problem_from_payload(payload)
    assert problem.names == ("x", "y")


def test_pareto_filter_does_not_delete_archived_candidates() -> None:
    candidates = [
        SolverCandidate("sol1", "p", "milp", True, 10.0, 0),
        SolverCandidate("sol2", "p", "milp", True, 8.0, 0),
        SolverCandidate("sol3", "p", "milp", False, 1.0, 2),
    ]

    frontier = pareto_candidates(candidates, sense="minimize")

    assert [item.id for item in frontier] == ["sol2"]
    assert len(candidates) == 3


class FirstActionTimeoutGateway:
    def __init__(self) -> None:
        self.profile = ModelProfile()
        self.timeouts: list[float | None] = []

    async def call(self, *args: Any, **kwargs: Any) -> ModelTurn:
        timeout = kwargs.get("timeout_override")
        self.timeouts.append(timeout)
        await asyncio.sleep(float(timeout or 0.01))
        return ModelTurn(finish_reason="transport_timeout")


@pytest.mark.asyncio
async def test_baseline_deadlines_disabled_do_not_override_model_timeout(
    tmp_path,
) -> None:
    settings = Settings(
        baseline_deadline_enabled=False,
        max_transport_timeouts=1,
        checkpoint_enabled=False,
        verification_enabled=False,
    )
    gateway = FirstActionTimeoutGateway()
    observer = Observer(audit_enabled=True, audit_path=tmp_path / "audit.jsonl")
    runner = AgentRunner(
        TaskEnvelope(
            session="baseline-no-deadline",
            instruction="Produce an engineering artifact",
            workdir="/app",
            limits={"agent_timeout_sec": 600},
        ),
        FakeTransport(),
        settings,
        observer,
        gateway,
    )

    summary = await runner._execute_loop()

    assert "Model transport timed out repeatedly" in summary
    assert gateway.timeouts == [None]
    observer.close()
    records = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    event_names = {record["event"] for record in records}
    assert "execute.first_action_recovery" not in event_names
    assert "execute.first_action_timeout" not in event_names
    assert "execute.first_artifact_timeout" not in event_names
    assert "execute.baseline_timeout" not in event_names


@pytest.mark.asyncio
async def test_first_action_deadline_recovers_once_then_stops(
    tmp_path,
) -> None:
    settings = Settings(
        first_action_timeout_sec=1,
        first_action_recovery_sec=1,
        baseline_deadline_enabled=True,
        max_transport_timeouts=2,
        checkpoint_enabled=False,
        verification_enabled=False,
    )
    gateway = FirstActionTimeoutGateway()
    observer = Observer(audit_enabled=True, audit_path=tmp_path / "audit.jsonl")
    runner = AgentRunner(
        TaskEnvelope(
            session="first-action",
            instruction="Produce an engineering artifact",
            workdir="/app",
            limits={"agent_timeout_sec": 600},
        ),
        FakeTransport(),
        settings,
        observer,
        gateway,
    )

    summary = await runner._execute_loop()

    assert "First-action deadline" in summary
    assert len(gateway.timeouts) == 2
    assert all(value is not None and value <= 1.1 for value in gateway.timeouts)
    observer.close()
    records = [
        json.loads(line)
        for line in (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    event_names = {record["event"] for record in records}
    assert "execute.first_action_recovery" in event_names
    assert "execute.first_action_timeout" in event_names
    assert runner.state.archive[0] == {
        "role": "user",
        "content": "Produce an engineering artifact",
    }
