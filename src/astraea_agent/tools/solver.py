"""Model-facing constraint solver tool backed by task-container Python."""
from __future__ import annotations

import json
from typing import Any

from ..runtime.solver import (
    compile_solver_script,
    pareto_candidates,
    problem_from_payload,
    problem_hash,
)
from ..state import SolverCandidate
from .compute import execute_python_script
from .registry import ToolContext

_VARIABLE_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "pattern": "^[A-Za-z_][A-Za-z0-9_]*$"},
        "kind": {"type": "string", "enum": ["continuous", "integer", "binary"]},
        "lower_bound": {"type": "number"},
        "upper_bound": {"type": "number"},
    },
    "required": ["name"],
    "additionalProperties": False,
}
_CONSTRAINT_SCHEMA = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "minLength": 1},
        "expression": {
            "type": "string",
            "minLength": 1,
            "description": "One Python comparison, e.g. x + y <= 10.",
        },
        "hard": {"type": "boolean"},
    },
    "required": ["id", "expression"],
    "additionalProperties": False,
}
_OBJECTIVE_SCHEMA = {
    "type": "object",
    "properties": {
        "expression": {"type": "string", "minLength": 1},
        "sense": {"type": "string", "enum": ["minimize", "maximize"]},
    },
    "required": ["expression", "sense"],
    "additionalProperties": False,
}

SOLVE_CONSTRAINTS_SCHEMA = {
    "type": "object",
    "properties": {
        "variables": {
            "type": "array",
            "minItems": 1,
            "maxItems": 100,
            "items": _VARIABLE_SCHEMA,
        },
        "constraints": {
            "type": "array",
            "maxItems": 500,
            "items": _CONSTRAINT_SCHEMA,
        },
        "objective": _OBJECTIVE_SCHEMA,
        "solver": {
            "type": "string",
            "enum": ["auto", "linprog", "milp", "cp_sat", "scipy"],
        },
        "max_candidates": {"type": "integer", "minimum": 1, "maximum": 20},
    },
    "required": ["variables", "objective"],
    "additionalProperties": False,
}


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


async def solve_constraints(
    args: dict[str, Any], ctx: ToolContext
) -> tuple[str, dict[str, Any]]:
    problem = problem_from_payload(args)
    digest = problem_hash(problem)
    script = compile_solver_script(
        problem,
        time_limit_sec=ctx.settings.solver_time_limit_sec,
    )
    ctx.observer.audit_event(
        "solver.compiled",
        problem_hash=digest,
        solver=problem.solver,
        script=script,
    )
    content, execution_metadata = await execute_python_script(
        script,
        ctx,
        timeout_sec=ctx.settings.solver_time_limit_sec + 30,
        output_chars=ctx.settings.max_compute_output_chars,
    )
    envelope = json.loads(content)
    result = envelope.get("result")
    if not isinstance(result, dict):
        return content, {
            **execution_metadata,
            "problem_hash": digest,
            "solver_status": "no_result",
        }

    archived: list[SolverCandidate] = []
    raw_candidates = result.get("candidates", [])
    if isinstance(raw_candidates, list):
        for raw in raw_candidates:
            if not isinstance(raw, dict):
                continue
            raw_variables = raw.get("variables")
            raw_status = raw.get("constraint_status")
            if not isinstance(raw_variables, dict) or not isinstance(raw_status, dict):
                continue
            variables = {
                str(name): value
                for name, raw_value in raw_variables.items()
                if (value := _number(raw_value)) is not None
            }
            statuses = {
                str(name): bool(value)
                for name, value in raw_status.items()
            }
            objective_value = _number(raw.get("objective"))
            feasible = bool(raw.get("feasible", all(statuses.values())))
            violation_count = int(
                raw.get("violation_count", sum(not value for value in statuses.values()))
            )
            archived.append(
                ctx.state.add_solver_candidate(
                    problem_hash=digest,
                    solver=str(raw.get("solver", result.get("solver", problem.solver))),
                    feasible=feasible,
                    objective_value=objective_value,
                    violation_count=violation_count,
                    variables=variables,
                    constraint_status=statuses,
                    metadata={
                        "objective_sense": problem.objective_sense,
                        "script_path": execution_metadata.get("script_path", ""),
                    },
                )
            )

    pareto = pareto_candidates(archived, sense=problem.objective_sense)
    result["candidate_ids"] = [item.id for item in archived]
    result["pareto_candidate_ids"] = [item.id for item in pareto]
    if archived:
        feasible_candidates = [item for item in archived if item.feasible]
        summary = (
            f"Solver {result.get('solver', problem.solver)} archived {len(archived)} "
            f"candidate(s); feasible={len(feasible_candidates)}; "
            f"pareto={len(pareto)}; problem={digest}."
        )
        evidence = ctx.state.add_evidence(
            "derived",
            f"solver:{digest}",
            summary,
            metadata={
                "problem_hash": digest,
                "candidate_ids": [item.id for item in archived],
                "pareto_candidate_ids": [item.id for item in pareto],
                "solver_status": result.get("status", ""),
            },
        )
        result["evidence_id"] = evidence.id
        ctx.observer.audit_event(
            "solver.candidates_archived",
            problem_hash=digest,
            candidate_ids=[item.id for item in archived],
            pareto_candidate_ids=[item.id for item in pareto],
            evidence_id=evidence.id,
        )

    conflict_ids = result.get("conflict_constraint_ids") or result.get(
        "conflict_candidates"
    )
    if result.get("status") == "infeasible" and isinstance(conflict_ids, list):
        result["conflict_constraint_ids"] = [str(item) for item in conflict_ids]
        evidence = ctx.state.add_evidence(
            "derived",
            f"solver:{digest}",
            f"Solver reported infeasible; conflict candidates: {conflict_ids}",
            metadata={
                "problem_hash": digest,
                "solver_status": "infeasible",
                "conflict_constraint_ids": [str(item) for item in conflict_ids],
            },
        )
        result["evidence_id"] = evidence.id
        ctx.observer.audit_event(
            "solver.infeasible",
            problem_hash=digest,
            conflict_constraint_ids=[str(item) for item in conflict_ids],
            evidence_id=evidence.id,
        )

    response = {
        "ok": bool(envelope.get("ok")),
        "exit_code": envelope.get("exit_code"),
        "timed_out": envelope.get("timed_out"),
        "result": result,
    }
    metadata = {
        **execution_metadata,
        "problem_hash": digest,
        "solver_status": result.get("status", ""),
        "candidate_count": len(archived),
        "pareto_candidate_ids": [item.id for item in pareto],
        "evidence_id": result.get("evidence_id", ""),
    }
    return json.dumps(response, ensure_ascii=False, separators=(",", ":")), metadata
