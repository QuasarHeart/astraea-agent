"""Deterministic checks: state ledger + container-native format gate."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from ..deliverables import delivery_path_candidates, delivery_spec_parts
from ..parsing.units import unit_spec
from ..state import TaskState

if TYPE_CHECKING:
    from ..tools.registry import ToolContext


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    severity: Literal["error", "warning", "info"]
    code: str
    message: str
    source: str = ""


class DeterministicVerifier:
    def run(self, state: TaskState, *, final: bool = False) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []
        if not state.graded_deliveries():
            requires_files = any(
                path.startswith("/") or PurePosixPath(path).suffix
                for path in state.contract.deliverables
            )
            issues.append(
                ValidationIssue(
                    "error" if requires_files else "warning",
                    "no_deliveries",
                    "No deliveries registered",
                    "delivery_manifest",
                )
            )
        for delivery in state.graded_deliveries():
            if delivery.status in {"missing", "invalid"}:
                issues.append(
                    ValidationIssue(
                        "error",
                        "delivery_missing",
                        f"Delivery file unavailable: {delivery.path}",
                        delivery.path,
                    )
                )
            artifact = delivery.metadata.get("artifact", {})
            artifact_status = artifact.get("status")
            if artifact_status == "failed":
                issues.append(
                    ValidationIssue(
                        "error",
                        "artifact_parse_failed",
                        f"File parsing failed: {delivery.path}",
                        delivery.path,
                    )
                )
            elif artifact_status == "unsupported":
                issues.append(
                    ValidationIssue(
                        "warning",
                        "artifact_unsupported",
                        f"File type not yet supported for structured parsing: {delivery.path}",
                        delivery.path,
                    )
                )

        for calculation in state.calculations.values():
            spec = unit_spec(calculation.quantity.unit)
            if spec is None:
                # Unknown units (bespoke project tokens, currency, novel
                # compounds) are advisory only; they must never force a
                # repair round by themselves.
                issues.append(
                    ValidationIssue(
                        "warning",
                        "unknown_unit",
                        f"Calculation {calculation.id} unknown unit: {calculation.quantity.unit}",
                        calculation.id,
                    )
                )
            elif list(spec.dimension) != calculation.quantity.dimension:
                issues.append(
                    ValidationIssue(
                        "error",
                        "dimension_mismatch",
                        f"Calculation {calculation.id} has inconsistent units/dimensions",
                        calculation.id,
                    )
                )
            if not calculation.source_refs:
                issues.append(
                    ValidationIssue(
                        "warning",
                        "missing_source",
                        f"Calculation {calculation.id} lacks a source",
                        calculation.id,
                    )
                )
            if calculation.status == "failed":
                issues.append(
                    ValidationIssue(
                        "error",
                        "calculation_failed",
                        f"Calculation {calculation.id} failed validation",
                        calculation.id,
                    )
                )

        for requirement in state.requirements.values():
            if requirement.status == "superseded":
                continue
            if requirement.hard_constraint and not requirement.acceptance_test:
                issues.append(
                    ValidationIssue(
                        "warning",
                        "missing_acceptance",
                        f"Hard requirement {requirement.id} lacks acceptance criteria",
                        requirement.source,
                    )
                )
            if not requirement.hard_constraint:
                continue
            has_evidence = any(
                evidence_id in state.evidence
                and not state.evidence[evidence_id].metadata.get("stale_after_write")
                for evidence_id in requirement.evidence_ids
            )
            if requirement.verification_status == "violated":
                issues.append(
                    ValidationIssue(
                        "error",
                        "constraint_violated",
                        f"Hard requirement {requirement.id} is violated",
                        requirement.id,
                    )
                )
            elif not has_evidence:
                issues.append(
                    ValidationIssue(
                        "error" if final else "warning",
                        "constraint_evidence_missing",
                        f"Hard requirement {requirement.id} lacks evidence",
                        requirement.id,
                    )
                )
            elif requirement.verification_status not in {"satisfied", "inferred"}:
                issues.append(
                    ValidationIssue(
                        "error" if final else "warning",
                        "constraint_unverified",
                        f"Hard requirement {requirement.id} is not verified",
                        requirement.id,
                    )
                )

        for constraint in state.constraints.values():
            if constraint.requirement_id or constraint.status != "violated":
                continue
            issues.append(
                ValidationIssue(
                    "error",
                    "constraint_violated",
                    f"Constraint is violated: {constraint.text}",
                    constraint.id,
                )
            )

        for standard in state.standards.values():
            if standard.status == "superseded":
                continue
            missing = [
                name
                for name, value in (
                    ("edition", standard.edition),
                    ("clause", standard.clause),
                    ("source", standard.source),
                )
                if not value
            ]
            if missing:
                issues.append(
                    ValidationIssue(
                        "warning",
                        "incomplete_standard",
                        f"Standard {standard.code} missing {', '.join(missing)}",
                        standard.source,
                    )
                )
        return issues


def format_issues(issues: list[ValidationIssue]) -> str:
    if not issues:
        return "Deterministic checks found no issues"
    return "\n".join(
        f"- [{issue.severity}] {issue.code}: {issue.message} ({issue.source})" for issue in issues
    )


# Container-native gate script: generic format / template / verbatim checks
# executed inside the task container where the full engineering toolchain
# (PyMuPDF, openpyxl, ezdxf, ifcopenshell) is available.
_CONTAINER_GATE_SCRIPT = r"""
import json, os, sys, zipfile, re, hashlib
workdir = {WORKDIR!r}
deliverables = {DELIVERABLES!r}
issues = []
def err(code, msg, src=""):
    issues.append({"severity": "error", "code": code, "message": msg, "source": src})
def warn(code, msg, src=""):
    issues.append({"severity": "warning", "code": code, "message": msg, "source": src})
# 1. existence / non-empty
for path in deliverables:
    if not os.path.isabs(path):
        path = os.path.join(workdir, path)
    if not os.path.isfile(path):
        err("gate_missing", f"Deliverable missing: {path}", path)
        continue
    size = os.path.getsize(path)
    if size == 0:
        err("gate_empty", f"Deliverable empty: {path}", path)
    # 2. zip structure
    if path.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(path) as z:
                infos = z.infolist()
                if len(infos) > 200:
                    err("gate_zip_many", f"zip has {len(infos)} entries (>200)", path)
                total = sum(i.file_size for i in infos)
                if total > 100*1024*1024:
                    err("gate_zip_large", f"zip uncompressed {total} exceeds 100MB", path)
                for i in infos:
                    if i.file_size == 0 and not i.is_dir():
                        warn("gate_zip_zero", f"zip entry zero-byte: {i.filename}", path)
        except Exception as e:
            err("gate_zip_corrupt", f"zip unreadable: {e}", path)
    # 3. excel formula errors
    if path.lower().endswith(".xlsx"):
        try:
            from openpyxl import load_workbook
            wb = load_workbook(path, data_only=True, read_only=True)
            bad = []
            for ws in wb.worksheets:
                for row in ws.iter_rows():
                    for cell in row:
                        v = cell.value
                        errs_excel = ("#REF!", "#NAME?", "#VALUE!", "#DIV/0!", "#N/A")
                        if isinstance(v, str) and v.strip() in errs_excel:
                            bad.append(f"{ws.title}!{cell.coordinate}={v}")
            wb.close()
            if bad:
                err("gate_excel_error", f"Excel errors: {'; '.join(bad[:5])}", path)
        except Exception as e:
            warn("gate_excel_unchecked", f"excel check skipped: {e}", path)
    # 4. IFC header / entities
    if path.lower().endswith(".ifc"):
        try:
            with open(path, "r", encoding="utf-8", errors="ignore") as fh:
                head = fh.read(20000)
            if "IFC4" not in head and "IFC2X" not in head and "IFC" not in head:
                err("gate_ifc_schema", "IFC header has no recognized schema", path)
            if "IFCPROJECT" not in head.upper():
                warn("gate_ifc_noproject", "IfcProject not found in header", path)
            try:
                import ifcopenshell
                m = ifcopenshell.open(path)
                if len(m.by_type("IfcProject")) == 0:
                    err("gate_ifc_noproject", "ifcopenshell: no IfcProject", path)
                if len(list(m)) == 0:
                    err("gate_ifc_empty", "ifcopenshell: no entities", path)
                try:
                    import ifcopenshell.validate as validate
                    validation_logger = validate.json_logger()
                    validate.validate(m, validation_logger)
                    for statement in validation_logger.statements:
                        if statement.get("level") == "error":
                            message = str(statement.get("message", "IFC schema error"))[:500]
                            if (
                                "IfcGloballyUniqueId" in message
                                or "Guid first character" in message
                            ):
                                warn("gate_ifc_schema_warning", message, path)
                            else:
                                err("gate_ifc_schema", message, path)
                except ImportError:
                    pass
                except Exception as e:
                    warn("gate_ifc_schema_unchecked", f"ifc schema validation skipped: {e}", path)
            except ImportError:
                pass
            except Exception as e:
                err("gate_ifc_parse", f"ifcopenshell parse failed: {e}", path)
        except Exception as e:
            warn("gate_ifc_unchecked", f"ifc check skipped: {e}", path)
    # 5. DXF entities
    if path.lower().endswith(".dxf"):
        try:
            import ezdxf
            doc = ezdxf.readfile(path)
            n = sum(1 for _ in doc.modelspace())
            if n == 0:
                err("gate_dxf_empty", "DXF modelspace empty", path)
        except ImportError:
            pass
        except Exception as e:
            err("gate_dxf_parse", f"ezdxf parse failed: {e}", path)
# 6. schema alignment: templates/*.schema.json vs same-stem csv/json
try:
    for root, _, files in os.walk(workdir, followlinks=True):
        if "templates" not in root.split(os.sep):
            continue
        for fn in files:
            if not fn.endswith(".schema.json"):
                continue
            schema_path = os.path.join(root, fn)
            stem = fn.replace(".schema.json", "")
            try:
                schema = json.load(open(schema_path, "r", encoding="utf-8", errors="ignore"))
                required = []
                if isinstance(schema, dict):
                    required = (schema.get("required") or schema.get("columns") or [])
                # find sibling deliverable with same stem
                for dp in deliverables:
                    same_stem = os.path.splitext(os.path.basename(dp))[0] == stem
                    if same_stem and dp.lower().endswith((".csv", ".json")):
                        if dp.lower().endswith(".csv"):
                            with open(dp, "r", encoding="utf-8", errors="ignore") as fh:
                                header = fh.readline().strip()
                            cols = [c.strip().strip('"') for c in header.split(",")]
                            for req in required:
                                if isinstance(req, str) and req not in cols:
                                    err("gate_schema", f"csv header missing column {req}", dp)
                        elif dp.lower().endswith(".json"):
                            try:
                                fh = open(dp, "r", encoding="utf-8", errors="ignore")
                                payload = json.load(fh)
                                keys = set(payload.keys()) if isinstance(payload, dict) else set()
                                for req in required:
                                    if isinstance(req, str) and req not in keys:
                                        err("gate_schema", f"json keys missing {req}", dp)
                            except Exception as e:
                                err("gate_schema", f"json invalid: {e}", dp)
            except Exception:
                pass
except Exception:
    pass
# 7. verbatim guard (14-word windows)
def words(text):
    return re.findall(r"[A-Za-z0-9]+", text.lower())
def texts_of(path):
    out = []
    try:
        if path.lower().endswith((".md", ".txt")):
            out.append(open(path, "r", encoding="utf-8", errors="ignore").read())
        elif path.lower().endswith(".docx"):
            try:
                import docx
                d = docx.Document(path)
                out.append("\n".join(p.text for p in d.paragraphs))
            except Exception:
                pass
    except Exception:
        pass
    return out
try:
    # collect source texts from workdir standards-ish dirs (read-only scan)
    src_texts = []
    for root, _, files in os.walk(workdir, followlinks=True):
        low = root.lower()
        if any(k in low for k in ("standard", "spec", "norm", "code", "regulat")):
            for fn in files:
                fp = os.path.join(root, fn)
                src_texts.extend(texts_of(fp))
        if len(src_texts) > 50:
            break
    deliver_texts = []
    for dp in deliverables:
        if dp.lower().endswith((".md", ".txt", ".docx")):
            deliver_texts.append((dp, "".join(texts_of(dp))))
    for dp, dtext in deliver_texts:
        dw = words(dtext)
        if len(dw) < 14:
            continue
        dw_set = set(tuple(dw[i:i+14]) for i in range(len(dw)-13))
        for stext in src_texts:
            sw = words(stext)
            for i in range(len(sw)-13):
                if tuple(sw[i:i+14]) in dw_set:
                    err("gate_verbatim", "14-word verbatim match with source text", dp)
                    break
            else:
                continue
            break
except Exception:
    pass
print(json.dumps(issues, ensure_ascii=False))
"""


class ContainerDeterministicGate:
    """Run the container-native format gate (best-effort, never raises)."""

    def __init__(self, observer: Any | None = None) -> None:
        self.observer = observer

    async def check(
        self,
        state: TaskState,
        ctx: ToolContext,
        snapshot: Any | None = None,
    ) -> list[ValidationIssue]:
        resolved_paths: set[str] = set()
        known_paths: set[str] = set()
        for item in state.deliveries.values():
            try:
                normalized = ctx.path_policy.normalize(item.path)
            except ValueError:
                continue
            known_paths.add(normalized)
            if item.graded:
                resolved_paths.add(normalized)
        paths = set(resolved_paths)
        snapshot_paths = {
            str(line).split("\t", 1)[0]
            for line in (getattr(snapshot, "tree_lines", None) or [])
            if str(line).startswith("/")
        }
        for raw in state.contract.deliverables:
            path, _ = delivery_spec_parts(raw)
            if not path:
                continue
            candidates = delivery_path_candidates(
                path,
                workdir=state.workdir,
                snapshot=snapshot,
                normalize=ctx.path_policy.normalize,
            )
            if any(candidate in resolved_paths for candidate in candidates):
                continue
            matched = next(
                (candidate for candidate in candidates if candidate in known_paths),
                None,
            )
            if matched is None:
                matched = next(
                    (candidate for candidate in candidates if candidate in snapshot_paths),
                    None,
                )
            if matched is not None:
                paths.add(matched)
                continue
            try:
                paths.add(ctx.path_policy.normalize(path))
            except ValueError:
                continue
        deliverables = sorted(paths)
        if not deliverables:
            return []
        script = _CONTAINER_GATE_SCRIPT.replace("{WORKDIR!r}", repr(state.workdir)).replace(
            "{DELIVERABLES!r}", repr(deliverables)
        )
        command = f"python3 <<'PYEOF'\n{script}\nPYEOF"
        try:
            result = await ctx.transport.request(
                {"type": "exec", "command": command, "timeout_sec": 120},
                timeout_sec=ctx.budget.clipped_timeout(120),
            )
        except Exception as exc:
            if self.observer is not None:
                self.observer.audit_event(
                    "verification.container_gate_failed", error=type(exc).__name__
                )
            return [
                ValidationIssue(
                    "error",
                    "container_gate_failed",
                    f"Container gate could not run: {type(exc).__name__}",
                    "container_gate",
                )
            ]
        if result.get("timed_out") or result.get("exit_code") != 0:
            detail = str(result.get("output", ""))[-1000:]
            return [
                ValidationIssue(
                    "error",
                    "container_gate_failed",
                    "Container gate exited unsuccessfully: " + detail,
                    "container_gate",
                )
            ]
        output = str(result.get("output", "")).strip()
        if output == "ok":
            return []
        if not output:
            return [
                ValidationIssue(
                    "error",
                    "container_gate_invalid_output",
                    "Container gate returned no result",
                    "container_gate",
                )
            ]
        # The gate prints a single JSON array on stdout; take the last line.
        line = output.splitlines()[-1] if output.splitlines() else output
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            start = line.find("[")
            if start < 0:
                return [
                    ValidationIssue(
                        "error",
                        "container_gate_invalid_output",
                        "Container gate returned invalid JSON",
                        "container_gate",
                    )
                ]
            try:
                payload = json.loads(line[start:])
            except json.JSONDecodeError:
                return [
                    ValidationIssue(
                        "error",
                        "container_gate_invalid_output",
                        "Container gate returned invalid JSON",
                        "container_gate",
                    )
                ]
        issues: list[ValidationIssue] = []
        if isinstance(payload, list):
            for item in payload:
                if not isinstance(item, dict):
                    continue
                severity = str(item.get("severity", "warning"))
                if severity not in {"error", "warning", "info"}:
                    severity = "warning"
                issues.append(
                    ValidationIssue(
                        severity,  # type: ignore[arg-type]
                        str(item.get("code", "gate_issue")),
                        str(item.get("message", "")),
                        str(item.get("source", "")),
                    )
                )
        return issues
