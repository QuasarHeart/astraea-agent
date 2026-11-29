"""Generic constraint intermediate representation and task-side solver compiler."""
# ruff: noqa: E501  # Generated solver source keeps executable statements compact.
from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass
from typing import Any

from ..state import SolverCandidate

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SOLVERS = {"auto", "linprog", "milp", "cp_sat", "scipy"}
_KINDS = {"continuous", "integer", "binary"}


@dataclass(frozen=True, slots=True)
class SolverVariable:
    name: str
    kind: str
    lower_bound: float
    upper_bound: float


@dataclass(frozen=True, slots=True)
class SolverConstraint:
    id: str
    expression: str
    hard: bool


@dataclass(frozen=True, slots=True)
class SolverProblem:
    variables: tuple[SolverVariable, ...]
    constraints: tuple[SolverConstraint, ...]
    objective_expression: str
    objective_sense: str
    solver: str
    max_candidates: int

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(item.name for item in self.variables)

    @property
    def all_integer(self) -> bool:
        return all(item.kind in {"integer", "binary"} for item in self.variables)


@dataclass(frozen=True, slots=True)
class LinearForm:
    coefficients: dict[str, float]
    constant: float

    def scaled(self, factor: float) -> LinearForm:
        return LinearForm(
            {name: value * factor for name, value in self.coefficients.items()},
            self.constant * factor,
        )

    def minus(self, other: LinearForm) -> LinearForm:
        names = set(self.coefficients) | set(other.coefficients)
        return LinearForm(
            {
                name: self.coefficients.get(name, 0.0)
                - other.coefficients.get(name, 0.0)
                for name in names
            },
            self.constant - other.constant,
        )


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{label} must be finite")
    return number


def problem_from_payload(payload: dict[str, Any]) -> SolverProblem:
    raw_variables = payload.get("variables")
    if not isinstance(raw_variables, list) or not raw_variables:
        raise ValueError("variables must be a non-empty array")
    variables: list[SolverVariable] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_variables):
        if not isinstance(raw, dict):
            raise ValueError(f"variables[{index}] must be an object")
        name = str(raw.get("name", "")).strip()
        if not _NAME_RE.fullmatch(name):
            raise ValueError(f"variables[{index}].name is not a valid identifier")
        if name in seen:
            raise ValueError(f"duplicate variable name: {name}")
        seen.add(name)
        kind = str(raw.get("kind", "continuous"))
        if kind not in _KINDS:
            raise ValueError(f"variables[{index}].kind is unsupported: {kind}")
        lower = _number(raw.get("lower_bound", 0), f"variables[{index}].lower_bound")
        upper = _number(raw.get("upper_bound", 1_000_000), f"variables[{index}].upper_bound")
        if lower > upper:
            raise ValueError(f"variables[{index}] has lower_bound above upper_bound")
        if kind == "binary":
            lower, upper = 0.0, 1.0
        if kind == "integer" and (not lower.is_integer() or not upper.is_integer()):
            raise ValueError(f"integer variable {name} requires integer bounds")
        variables.append(SolverVariable(name, kind, lower, upper))

    raw_constraints = payload.get("constraints", [])
    if not isinstance(raw_constraints, list):
        raise ValueError("constraints must be an array")
    constraints: list[SolverConstraint] = []
    constraint_ids: set[str] = set()
    for index, raw in enumerate(raw_constraints):
        if not isinstance(raw, dict):
            raise ValueError(f"constraints[{index}] must be an object")
        constraint_id = str(raw.get("id", "")).strip()
        expression = str(raw.get("expression", "")).strip()
        if not constraint_id:
            raise ValueError(f"constraints[{index}].id must not be empty")
        if constraint_id in constraint_ids:
            raise ValueError(f"duplicate constraint id: {constraint_id}")
        if not expression:
            raise ValueError(f"constraints[{index}].expression must not be empty")
        constraint_ids.add(constraint_id)
        constraints.append(
            SolverConstraint(constraint_id, expression, bool(raw.get("hard", True)))
        )

    objective = payload.get("objective")
    if not isinstance(objective, dict):
        raise ValueError("objective must be an object")
    objective_expression = str(objective.get("expression", "")).strip()
    objective_sense = str(objective.get("sense", "minimize"))
    if not objective_expression:
        raise ValueError("objective.expression must not be empty")
    if objective_sense not in {"minimize", "maximize"}:
        raise ValueError("objective.sense must be minimize or maximize")
    solver = str(payload.get("solver", "auto"))
    if solver not in _SOLVERS:
        raise ValueError(f"unsupported solver: {solver}")
    max_candidates = int(payload.get("max_candidates", 5))
    if not 1 <= max_candidates <= 20:
        raise ValueError("max_candidates must be between 1 and 20")
    return SolverProblem(
        tuple(variables),
        tuple(constraints),
        objective_expression,
        objective_sense,
        solver,
        max_candidates,
    )


def problem_hash(problem: SolverProblem) -> str:
    payload = {
        "variables": [asdict(item) for item in problem.variables],
        "constraints": [asdict(item) for item in problem.constraints],
        "objective": {
            "expression": problem.objective_expression,
            "sense": problem.objective_sense,
        },
        "solver": problem.solver,
        "max_candidates": problem.max_candidates,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def linear_form(expression: str, names: tuple[str, ...]) -> LinearForm:
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid linear expression: {expression}") from exc
    allowed = set(names)

    def visit(node: ast.AST) -> LinearForm:
        if isinstance(node, ast.Expression):
            return visit(node.body)
        if isinstance(node, ast.Name) and node.id in allowed:
            return LinearForm({node.id: 1.0}, 0.0)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            return LinearForm({}, float(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            value = visit(node.operand)
            return value if isinstance(node.op, ast.UAdd) else value.scaled(-1)
        if isinstance(node, ast.BinOp):
            left = visit(node.left)
            right = visit(node.right)
            if isinstance(node.op, ast.Add):
                return LinearForm(
                    {name: left.coefficients.get(name, 0.0) + right.coefficients.get(name, 0.0) for name in set(left.coefficients) | set(right.coefficients)},
                    left.constant + right.constant,
                )
            if isinstance(node.op, ast.Sub):
                return left.minus(right)
            if isinstance(node.op, ast.Mult):
                if left.coefficients and right.coefficients:
                    raise ValueError("variable-variable products are not linear")
                if left.coefficients:
                    return left.scaled(right.constant)
                return right.scaled(left.constant)
            if isinstance(node.op, ast.Div):
                if right.coefficients or right.constant == 0:
                    raise ValueError("linear division requires a non-zero constant denominator")
                return left.scaled(1.0 / right.constant)
        raise ValueError(f"unsupported linear expression: {expression}")

    return visit(tree)


def comparison_parts(expression: str, names: tuple[str, ...]) -> tuple[str, LinearForm, float]:
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"invalid constraint expression: {expression}") from exc
    if not isinstance(tree.body, ast.Compare) or len(tree.body.ops) != 1 or len(tree.body.comparators) != 1:
        raise ValueError(f"constraint must contain one comparison: {expression}")
    left = linear_form(ast.unparse(tree.body.left), names)
    right = linear_form(ast.unparse(tree.body.comparators[0]), names)
    op = tree.body.ops[0]
    if isinstance(op, (ast.Lt, ast.LtE)):
        return "ineq", left.minus(right), 0.0
    if isinstance(op, (ast.Gt, ast.GtE)):
        return "ineq", right.minus(left), 0.0
    if isinstance(op, ast.Eq):
        return "eq", left.minus(right), 0.0
    raise ValueError(f"unsupported comparison: {expression}")


def _linear_matrices(problem: SolverProblem) -> tuple[list[list[float]], list[float], list[list[float]], list[float]]:
    names = problem.names
    a_ub: list[list[float]] = []
    b_ub: list[float] = []
    a_eq: list[list[float]] = []
    b_eq: list[float] = []
    for constraint in problem.constraints:
        if not constraint.hard:
            continue
        kind, form, _ = comparison_parts(constraint.expression, names)
        row = [form.coefficients.get(name, 0.0) for name in names]
        rhs = -form.constant
        if kind == "ineq":
            a_ub.append(row)
            b_ub.append(rhs)
        else:
            a_eq.append(row)
            b_eq.append(rhs)
    return a_ub, b_ub, a_eq, b_eq


def compile_solver_script(problem: SolverProblem, *, time_limit_sec: int = 120) -> str:
    names = problem.names
    linear = True
    matrices: tuple[list[list[float]], list[float], list[list[float]], list[float]] | None = None
    objective_form: LinearForm | None = None
    try:
        matrices = _linear_matrices(problem)
        objective_form = linear_form(problem.objective_expression, names)
        for constraint in problem.constraints:
            if constraint.hard:
                comparison_parts(constraint.expression, names)
    except ValueError:
        linear = False
        matrices = None
        objective_form = None

    specs = [asdict(item) for item in problem.variables]
    hard = [[item.id, item.expression] for item in problem.constraints if item.hard]
    soft = [[item.id, item.expression] for item in problem.constraints if not item.hard]
    constraint_matrices: list[list[Any]] = []
    if linear:
        for item in problem.constraints:
            if not item.hard:
                continue
            kind, form, _ = comparison_parts(item.expression, names)
            constraint_matrices.append(
                [
                    item.id,
                    kind,
                    [form.coefficients.get(name, 0.0) for name in names],
                    -form.constant,
                ]
            )
    margins: list[list[Any]] = []
    for item in problem.constraints:
        if not item.hard:
            continue
        try:
            tree = ast.parse(item.expression, mode="eval").body
            kind, _, _ = comparison_parts(item.expression, names)
            if not isinstance(tree, ast.Compare):
                continue
            left = ast.unparse(tree.left)
            right = ast.unparse(tree.comparators[0])
            op = tree.ops[0]
            if isinstance(op, (ast.Gt, ast.GtE)):
                margin = f"({left}) - ({right})"
            elif isinstance(op, ast.Eq):
                margin = f"({left}) - ({right})"
            else:
                margin = f"({right}) - ({left})"
            margins.append([item.id, kind, margin])
        except (SyntaxError, ValueError):
            continue

    payload = {
        "SPECS": specs,
        "HARD": hard,
        "SOFT": soft,
        "MARGINS": margins,
        "CONSTRAINT_MATRICES": constraint_matrices,
        "OBJECTIVE": problem.objective_expression,
        "SENSE": problem.objective_sense,
        "REQUESTED": problem.solver,
        "MAX_CANDIDATES": problem.max_candidates,
        "TIME_LIMIT": max(1, int(time_limit_sec)),
        "LINEAR": linear,
        "A_UB": matrices[0] if matrices else [],
        "B_UB": matrices[1] if matrices else [],
        "A_EQ": matrices[2] if matrices else [],
        "B_EQ": matrices[3] if matrices else [],
        "C": [objective_form.coefficients.get(name, 0.0) for name in names] if objective_form else [],
        "OBJECTIVE_CONSTANT": objective_form.constant if objective_form else 0.0,
    }
    prelude = "\n".join(f"{key} = {value!r}" for key, value in payload.items())
    return f'''import importlib.util
import json
import math

{prelude}
NAMES = [item["name"] for item in SPECS]
BOUNDS = [(item["lower_bound"], item["upper_bound"]) for item in SPECS]
INTEGRALITY = [1 if item["kind"] in ("integer", "binary") else 0 for item in SPECS]
ALL_INTEGER = all(INTEGRALITY)
MATH_NS = {{"abs": abs, "min": min, "max": max, "sqrt": math.sqrt, "log": math.log, "exp": math.exp, "sin": math.sin, "cos": math.cos}}


def has_module(name):
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def evaluate(expression, values):
    namespace = dict(MATH_NS)
    namespace.update(values)
    return eval(expression, {{"__builtins__": {{}}}}, namespace)


def candidate(values, solver):
    status = {{}}
    for cid, expression in HARD:
        status[cid] = bool(evaluate(expression, values))
    return {{
        "solver": solver,
        "variables": values,
        "objective": float(evaluate(OBJECTIVE, values)),
        "constraint_status": status,
        "violation_count": sum(not value for value in status.values()),
        "feasible": all(status.values()),
    }}


def emit(result):
    print(json.dumps(result, ensure_ascii=False, separators=(",", ":")))


def unavailable(selected, module):
    emit({{"status": "unavailable", "solver": selected, "required_module": module,
           "available_solvers": [name for name, module in (("cp_sat", "ortools"), ("milp", "scipy"), ("linprog", "scipy"), ("scipy", "scipy")) if has_module(module)]}})


def solve_cpsat():
    if not ALL_INTEGER:
        emit({{"status": "unsupported", "solver": "cp_sat", "message": "cp_sat requires integer or binary variables"}})
        return
    from ortools.sat.python import cp_model
    model = cp_model.CpModel()
    variables = {{}}
    for item in SPECS:
        name = item["name"]
        if item["kind"] == "binary":
            variables[name] = model.new_bool_var(name)
        else:
            variables[name] = model.new_int_var(int(item["lower_bound"]), int(item["upper_bound"]), name)
    namespace = dict(MATH_NS)
    namespace.update(variables)
    for _, expression in HARD:
        model.add(eval(expression, {{"__builtins__": {{}}}}, namespace))
    objective = eval(OBJECTIVE, {{"__builtins__": {{}}}}, namespace)
    if SENSE == "maximize":
        model.maximize(objective)
    else:
        model.minimize(objective)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = TIME_LIMIT
    status = solver.solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        emit({{"status": "infeasible", "solver": "cp_sat", "solver_status": solver.status_name(status), "conflict_candidates": [cid for cid, _ in HARD]}})
        return
    values = {{name: float(solver.value(variable)) for name, variable in variables.items()}}
    emit({{"status": "ok", "solver": "cp_sat", "candidates": [candidate(values, "cp_sat")]}})


def linear_result(selected, items):
    a_ub = [item[2] for item in items if item[1] == "ineq"]
    b_ub = [item[3] for item in items if item[1] == "ineq"]
    a_eq = [item[2] for item in items if item[1] == "eq"]
    b_eq = [item[3] for item in items if item[1] == "eq"]
    if selected == "milp":
        import numpy as np
        from scipy.optimize import Bounds, LinearConstraint, milp
        c = np.array(C, dtype=float) * (1.0 if SENSE == "minimize" else -1.0)
        constraints = None
        if a_ub or a_eq:
            rows = list(a_ub) + list(a_eq)
            lower = [-np.inf] * len(a_ub) + list(b_eq)
            upper = list(b_ub) + list(b_eq)
            constraints = LinearConstraint(np.array(rows, dtype=float), np.array(lower, dtype=float), np.array(upper, dtype=float))
        return milp(c, integrality=np.array(INTEGRALITY), bounds=Bounds(np.array([b[0] for b in BOUNDS]), np.array([b[1] for b in BOUNDS])), constraints=constraints, options={{"time_limit": TIME_LIMIT if len(items) == len(CONSTRAINT_MATRICES) else min(TIME_LIMIT, 10)}})
    from scipy.optimize import linprog
    c = C if SENSE == "minimize" else [-value for value in C]
    return linprog(c, A_ub=a_ub or None, b_ub=b_ub or None, A_eq=a_eq or None, b_eq=b_eq or None, bounds=BOUNDS, method="highs")


def linear_conflict(selected):
    active = list(CONSTRAINT_MATRICES)
    if len(active) > 30:
        return [item[0] for item in active]
    for item in list(active):
        trial = [candidate for candidate in active if candidate[0] != item[0]]
        result = linear_result(selected, trial)
        if not result.success and getattr(result, "status", None) == 2:
            active = trial
    return [item[0] for item in active]


def solve_linear(selected):
    if selected == "linprog" and ALL_INTEGER:
        emit({{"status": "unsupported", "solver": "linprog", "message": "linprog does not support integer variables"}})
        return
    result = linear_result(selected, CONSTRAINT_MATRICES)
    if not result.success:
        conflict = linear_conflict(selected) if getattr(result, "status", None) == 2 else []
        emit({{"status": "infeasible", "solver": selected, "message": str(result.message), "conflict_constraint_ids": conflict}})
        return
    values = {{name: float(result.x[index]) for index, name in enumerate(NAMES)}}
    emit({{"status": "ok", "solver": selected, "candidates": [candidate(values, selected)]}})


def solve_scipy():
    if ALL_INTEGER:
        emit({{"status": "unsupported", "solver": "scipy", "message": "scipy fallback supports continuous variables only"}})
        return
    import numpy as np
    from scipy.optimize import minimize
    factor = 1.0 if SENSE == "minimize" else -1.0

    def objective(values):
        mapping = {{name: float(values[index]) for index, name in enumerate(NAMES)}}
        return factor * float(evaluate(OBJECTIVE, mapping))

    constraints = []
    for _, kind, margin in MARGINS:
        if kind == "eq":
            constraints.append({{"type": "eq", "fun": lambda values, expr=margin: float(evaluate(expr, {{name: float(values[index]) for index, name in enumerate(NAMES)}}))}})
        else:
            constraints.append({{"type": "ineq", "fun": lambda values, expr=margin: float(evaluate(expr, {{name: float(values[index]) for index, name in enumerate(NAMES)}}))}})
    lower = np.array([item[0] for item in BOUNDS], dtype=float)
    upper = np.array([item[1] for item in BOUNDS], dtype=float)
    starts = [(lower + upper) / 2.0, lower.copy(), upper.copy(), np.zeros(len(NAMES), dtype=float)]
    candidates = []
    for start in starts[:MAX_CANDIDATES]:
        start = np.clip(start, lower, upper)
        result = minimize(objective, start, method="SLSQP", bounds=list(zip(lower, upper)), constraints=constraints, options={{"maxiter": 500, "ftol": 1e-9}})
        values = {{name: float(result.x[index]) for index, name in enumerate(NAMES)}}
        item = candidate(values, "scipy")
        if item["feasible"]:
            candidates.append(item)
    candidates.sort(key=lambda item: item["objective"], reverse=SENSE == "maximize")
    emit({{"status": "ok" if candidates else "infeasible", "solver": "scipy", "candidates": candidates[:MAX_CANDIDATES], "conflict_candidates": [cid for cid, _ in HARD] if not candidates else []}})


try:
    if REQUESTED == "auto":
        if LINEAR and ALL_INTEGER and has_module("ortools"):
            SELECTED = "cp_sat"
        elif LINEAR and has_module("scipy"):
            SELECTED = "milp"
        elif has_module("scipy"):
            SELECTED = "scipy"
        else:
            emit({{"status": "unavailable", "solver": "auto", "message": "no supported solver package is installed in the task container"}})
            raise SystemExit(0)
    else:
        SELECTED = REQUESTED
    required = {{"cp_sat": "ortools", "milp": "scipy", "linprog": "scipy", "scipy": "scipy"}}[SELECTED]
    if not has_module(required):
        unavailable(SELECTED, required)
    elif SELECTED == "cp_sat":
        solve_cpsat()
    elif SELECTED in ("milp", "linprog"):
        if not LINEAR:
            emit({{"status": "unsupported", "solver": SELECTED, "message": "selected solver requires a linear model"}})
        else:
            solve_linear(SELECTED)
    else:
        solve_scipy()
except SystemExit:
    raise
except Exception as exc:
    emit({{"status": "error", "solver": globals().get("SELECTED", REQUESTED), "error_type": type(exc).__name__, "message": str(exc)[:1000]}})
'''


def pareto_candidates(
    candidates: list[SolverCandidate], *, sense: str
) -> list[SolverCandidate]:
    """Return non-dominated candidates without deleting any archived candidate."""
    if not candidates:
        return []

    def dominates(left: SolverCandidate, right: SolverCandidate) -> bool:
        if left.feasible != right.feasible:
            return left.feasible
        if left.feasible:
            if left.objective_value is None:
                return False
            if right.objective_value is None:
                return True
            return (
                left.objective_value < right.objective_value
                if sense == "minimize"
                else left.objective_value > right.objective_value
            )
        if left.violation_count != right.violation_count:
            return left.violation_count < right.violation_count
        if left.objective_value is None or right.objective_value is None:
            return False
        return (
            left.objective_value < right.objective_value
            if sense == "minimize"
            else left.objective_value > right.objective_value
        )

    return [
        candidate
        for candidate in candidates
        if not any(
            other is not candidate and dominates(other, candidate)
            for other in candidates
        )
    ]
