"""PLE engineering agent main loop (single continuous timeline)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
from pathlib import PurePosixPath
from typing import Any

from ..audit import jsonable
from ..config import Settings
from ..context import ContextBudgetExceeded, ContextBuilder, load_prompt
from ..contracts import TaskEnvelope, ToolCall, ToolResult
from ..deliverables import (
    delivery_path_candidates,
    delivery_spec_parts,
    is_explicit_contract_delivery,
)
from ..mcp import MCPClient
from ..models import ModelGateway, profile_for
from ..observability import Observer
from ..ple import PLETransport, TaskCancelled
from ..runtime import (
    BootstrapProbe,
    Budget,
    BudgetExceeded,
    ConstraintLedger,
    DeliverableSnapshotManager,
    DeliverableTracker,
    Phase,
    TaskCheckpointStore,
    TaskKernel,
    WorkspaceEffectProbe,
    changed_nonempty_paths,
    classify_command,
)
from ..runtime.checkpoint import save_checkpoint
from ..security import RemotePathPolicy
from ..state import TaskState
from ..state.brief import TaskBriefStore
from ..state.task_skills import TaskSkillStore
from ..tools import ReadCache, ToolBudget, ToolContext, ToolExecutor
from ..tools.catalog import build_registry
from ..tools.compute import COMPUTE_ROOT
from ..tools.mcp_tools import register_exposed_mcp_tools
from ..tools.workspace import refresh_delivery_metadata
from ..verification import (
    ContainerDeterministicGate,
    DeterministicVerifier,
    ValidationIssue,
    format_issues,
)
from .loop_helpers import (
    MAX_TOOL_CALLS_PER_TURN,
    append_assistant_turn,
    append_skipped_tool_results,
    append_tool_results_batch,
    execute_tool_calls,
)
from .planning import PlanningAgent
from .skill_reviewer import TaskSkillReviewer
from .verifier import Verifier, parse_verdict

_LENGTH_NOTICE = (
    "[Runtime Notice] Your previous turn hit the single-turn output token limit "
    "(finish_reason=length) before emitting a complete tool call. Do NOT attempt to derive "
    "every equation or inline a massive file in a single response. Instead: (1) write a "
    "Python script in /tmp/astraea_work/ to compute/generate artifacts programmatically "
    "via run_python or run_command, or (2) write/edit files incrementally with "
    "write_file/edit_file."
)
_FOCUSED_RECOVERY_NOTICE = (
    "[Focused recovery] The previous two turns hit the output limit without a tool call. "
    "Do not repeat broad analysis. Use the current task state and emit one useful tool call now."
)
_REASONING_NOTICE = (
    "[Runtime Notice] Your previous turn spent too long on hidden reasoning. Keep the "
    "configured reasoning intensity unchanged, stop deliberating, and emit the next useful "
    "tool call from the saved task state. Do not reread unchanged files or re-derive the "
    "whole design."
)
_TRANSPORT_TIMEOUT_NOTICE = (
    "[Runtime Notice] The previous model request stalled before producing a tool call. "
    "Keep the configured reasoning intensity unchanged. Use the saved task state and emit "
    "the next useful tool call now. Do not reread unchanged files or repeat broad analysis."
)
_TOOL_CALL_LIMIT_NOTICE = (
    "[Runtime Notice] The previous turn emitted too many tool calls before execution. "
    "Keep the configured reasoning intensity unchanged and emit one useful tool call now. "
    "Do not batch repeated reads, searches, or state updates."
)
_BASELINE_ACTION_NOTICE = (
    "[Baseline mode] Produce the smallest runnable declared deliverable before optimizing. "
    "Do not try to solve or optimize the whole task before the first tool call; a rough "
    "runnable baseline is preferred over a delayed perfect design. Use run_python to "
    "write and execute a generator/checker script that creates a declared deliverable, use "
    "write_file for a baseline deliverable, or use run_command to create and verify it. "
    "Probe files, helper scripts, and temporary outputs do not count as the baseline. "
    "Do not survey the repository, reread unchanged sources, update task state, or "
    "perform broad layout optimization in this mode."
)
_FIRST_ACTION_NOTICE = (
    "[First-action deadline] Stop deriving and emit one concrete tool call now. "
    "Use run_python to create and run a minimal generator/checker script, write_file "
    "to create the artifact, or run_command to produce it. Do not hand-compute "
    "boundaries, enumerate alternatives, or repeat the whole design in hidden reasoning."
)
_BASELINE_CREATED_NOTICE = (
    "[Baseline accepted] A non-empty declared deliverable was created or changed and "
    "re-read successfully. Continue from that artifact: verify it, then optimize "
    "incrementally. Do not restart broad analysis."
)
_BASELINE_ACTION_TOOLS = {"write_file", "run_command", "run_python"}
_FEASIBILITY_NOTICE = (
    "[Feasibility solver] Hard constraints are not yet resolved. Build or extend a "
    "reusable checker with run_python or solve_constraints, run it, record concrete "
    "evidence with an update_task_state add_evidence operation, then call "
    "update_task_state with a set_requirement_status "
    "operation. Do not optimize soft objectives until every hard requirement is satisfied "
    "or inferred with evidence. Pending requirements: {pending}"
)
_FEASIBILITY_REPAIR_NOTICE = (
    "[Feasibility solver] A hard constraint is violated. Repair the smallest failing "
    "part, rerun the checker, and update the constraint ledger with new evidence. "
    "Violated requirements: {violated}"
)
_FEASIBILITY_EVIDENCE_NOTICE = (
    "[Feasibility evidence gate] Hard requirements are marked resolved, but runtime "
    "checks still block completion:\n{blockers}\n"
    "Repair the deliverables or rerun the checker, record fresh evidence, and update "
    "the constraint ledger. Do not start soft-objective optimization yet."
)
_BACKGROUND_SKILL_TASKS: set[asyncio.Task[None]] = set()


_EARLY_BASELINE_NOTICE = (
    "[Milestone Alert] Significant budget elapsed and no deliverable file has been "
    "created or updated on disk yet under the tracked deliverables. Write an initial "
    "minimal runnable baseline deliverable or generator skeleton first (even with "
    "conservative assumptions), verify it parses or executes, and then iterate in place."
)


class AgentRunner:
    def __init__(
        self,
        envelope: TaskEnvelope,
        transport: PLETransport,
        settings: Settings,
        observer: Observer,
        gateway: ModelGateway | None = None,
    ) -> None:
        self.envelope = envelope
        self.transport = transport
        self.settings = settings
        self.observer = observer
        self.state = TaskState.from_envelope(envelope)
        self.budget = Budget(envelope.limits.agent_timeout_sec)
        self.kernel = TaskKernel(observer)
        model_name = os.environ.get("ASTRAEA_MODEL_NAME") or os.environ.get(
            "MODEL_NAME", "unknown-model"
        )
        self.profile = gateway.profile if gateway is not None else profile_for(model_name, settings)
        self.gateway = gateway or ModelGateway(settings, self.profile, observer)
        self.context_builder = ContextBuilder(
            settings,
            self.profile,
            summary_gateway=self.gateway,
            summary_usage_callback=self._report_usage,
            summary_observer=observer,
        )
        self.mcp = MCPClient(transport, observer)
        self.registry = build_registry()
        self.executor = ToolExecutor(self.registry, settings, observer)
        self.tool_context = ToolContext(
            transport=transport,
            state=self.state,
            budget=self.budget,
            settings=settings,
            observer=observer,
            mcp=self.mcp,
            path_policy=RemotePathPolicy(envelope.workdir),
            exec_timeout_sec=envelope.limits.exec_timeout_sec,
            max_output_bytes=envelope.limits.max_output_bytes,
            max_write_bytes=envelope.limits.max_write_bytes,
            tool_budget=ToolBudget(settings.max_tool_calls),
            read_semaphore=asyncio.Semaphore(max(1, settings.max_read_concurrency)),
            read_cache=ReadCache(
                settings.read_cache_max_entries, settings.read_cache_max_chars
            ),
        )
        self.mcp.set_schema_token_limit(
            max(0, self.profile.max_context_tokens - self.profile.effective_max_output_tokens)
        )
        self.model_calls = 0
        self.tool_calls = 0
        self.outcome = "running"
        self.brief_store: TaskBriefStore | None = None
        self.last_issues: list[ValidationIssue] = []
        self.model_needs_repair = False
        self.verification_incomplete = False
        self._output_recoveries = 0
        self.snapshot: Any = None
        self._tracker = DeliverableTracker(observer)
        self._snapshots = DeliverableSnapshotManager(observer)
        self._gate = ContainerDeterministicGate(observer)
        self._effect_probe = WorkspaceEffectProbe(observer)
        self._checkpoints = (
            TaskCheckpointStore(self.state.session) if settings.checkpoint_enabled else None
        )
        self._early_baseline_sent = False
        self._gate_interceptions = 0
        self._recent_calls: list[tuple[str, str, bool]] = []
        self._loop_warned = False
        self._tool_rounds_since_review = 0
        self.skill_store: TaskSkillStore | None = None
        self._skill_review_tasks: set[asyncio.Task[None]] = set()

    async def _report_usage(self, turn: Any) -> None:
        try:
            await self.transport.usage(
                self.gateway.model,
                turn.usage.input_tokens,
                turn.usage.output_tokens,
                turn.usage.cache_read_tokens,
            )
        except Exception:
            self.observer.emit("usage.report_failed")

    async def _transition(self, target: Phase) -> None:
        previous = self.kernel.phase
        self.kernel.transition(target)
        if previous != target:
            self.state.phase_status[previous.value] = (
                "interrupted" if target in {Phase.CANCELLED, Phase.ABORTED} else "done"
            )
        self.state.current_phase = target.value
        if target not in {Phase.DONE, Phase.CANCELLED, Phase.ABORTED}:
            self.state.phase_status[target.value] = "in_progress"
        else:
            self.state.phase_status[target.value] = "done"
        await save_checkpoint(self._checkpoints, self.state, self.observer, target.value)

    async def _report_stage_usage(self, turn: Any) -> None:
        self.model_calls += 1
        await self._report_usage(turn)

    async def _survey(self) -> None:
        # Backward-compatible alias (older runners called this survey).
        await self._bootstrap()

    async def _bootstrap(self) -> None:
        await self._transition(Phase.SURVEY)
        if self.envelope.mcp_servers:
            try:
                await self.mcp.initialize(self.envelope.mcp_servers)
            except Exception as exc:
                self.observer.emit("mcp.initialize_failed", error=type(exc).__name__)
                await self.transport.log("MCP init failed; continuing with file and command tools")
        probe = BootstrapProbe(self.observer)
        self.snapshot = await probe.run(self.envelope, self.tool_context)
        self.snapshot.mcp_catalog_summary = self.mcp.domain_summary()
        self.state.workspace_summary = self.snapshot.render_workspace_map()[:4000]
        # Turn-0 is frozen: original instruction verbatim + harness map.
        # Keep only the immutable task objective in the persistent transcript.
        # The potentially large workspace inventory is supplied once to contract
        # analysis rather than pinned to every later execution request.
        self.state.archive = [{"role": "user", "content": self.state.instruction}]
        self.state.add_evidence(
            "file",
            self.envelope.workdir,
            "Bootstrap probe complete",
            metadata={
                "tree": len(self.snapshot.tree_lines),
                "hashes": len(self.snapshot.initial_hashes),
            },
        )
        if self.brief_store is not None:
            self.brief_store.sync()

    async def _pre_completion_check(self) -> str | None:
        """Return a blocking reason, or None when the stop may proceed."""
        self._refresh_delivery_grades()
        audit = await self._tracker.audit(self.state, self.snapshot, self.tool_context)
        shells = self._tracker.empty_shells(self.state, self.snapshot)
        issues = DeterministicVerifier().run(self.state)
        errors = [issue for issue in issues if issue.severity == "error"]
        blocking: list[str] = []
        if audit["missing"]:
            blocking.append(f"Missing deliverables: {', '.join(audit['missing'][:5])}")
        if shells:
            shells_text = ", ".join(shells[:5])
            blocking.append(f"Deliverables unchanged shells: {shells_text}")
        if not self.state.deliveries:
            expects_files = any(
                token in self.state.instruction.lower()
                for token in (
                    "submission",
                    "output/",
                    "deliver",
                    "file",
                    "report",
                    "model",
                    "zip",
                    "memo",
                )
            )
            if expects_files:
                blocking.append("No deliverable files on disk yet")
        if errors:
            blocking.append("Deterministic errors: " + format_issues(errors)[:800])
        if not blocking:
            return None
        return "\n".join(f"- {item}" for item in blocking)

    async def _after_tool_round(self) -> None:
        self._tool_rounds_since_review += 1
        if self._tool_rounds_since_review < 10:
            return
        self._tool_rounds_since_review = 0
        if self.skill_store is None or self.budget.soft_remaining_sec == 0:
            return
        review_state = copy.deepcopy(self.state)
        archive_snapshot = copy.deepcopy(self.state.archive)
        review_state.archive = archive_snapshot
        task = asyncio.create_task(
            self._run_skill_review(review_state, archive_snapshot),
            name=f"skill-review-{self.state.session}-{self.tool_calls}",
        )
        self._skill_review_tasks.add(task)
        _BACKGROUND_SKILL_TASKS.add(task)
        task.add_done_callback(self._on_skill_review_done)
        task.add_done_callback(self._release_background_task)

    def _on_skill_review_done(self, task: asyncio.Task[None]) -> None:
        self._skill_review_tasks.discard(task)
        if task.cancelled():
            self.observer.audit_event("skill_review.cancelled")
            return
        error = task.exception()
        if error is not None:
            self.observer.audit_event(
                "skill_review.failed", error=f"{type(error).__name__}: {error}"
            )

    async def _run_skill_review(
        self, state_snapshot: TaskState, archive_snapshot: list[dict[str, Any]]
    ) -> None:
        if self.skill_store is None:
            return
        review_gateway = ModelGateway(self.settings, self.profile, self.observer)
        reviewer = TaskSkillReviewer(
            state_snapshot,
            review_gateway,
            self.settings,
            self.observer,
            Budget(None),
            self._report_skill_review_usage,
        )
        try:
            await reviewer.review(archive_snapshot, self.skill_store)
        finally:
            await review_gateway.close()

    async def _report_skill_review_usage(self, turn: Any) -> None:
        self.observer.emit(
            "skill_review.usage",
            model=self.gateway.model,
            input_tokens=turn.usage.input_tokens,
            output_tokens=turn.usage.output_tokens,
        )

    async def _cleanup_after_skill_reviews(self, store: TaskBriefStore) -> None:
        while self._skill_review_tasks:
            await asyncio.gather(*tuple(self._skill_review_tasks), return_exceptions=True)
        store.cleanup()

    @staticmethod
    def _release_background_task(task: asyncio.Task[None]) -> None:
        _BACKGROUND_SKILL_TASKS.discard(task)
        if not task.cancelled():
            task.exception()

    def _progress_fingerprint(self) -> str:
        payload = {
            "state": self.state.prompt_summary(),
            "deliveries": sorted(
                (path, item.status, item.size or 0, item.sha256)
                for path, item in self.state.deliveries.items()
            ),
            "evidence": sorted(
                (
                    item.source,
                    item.sha256,
                    bool(item.metadata.get("excerpt_complete")),
                    bool(item.metadata.get("stale_after_write")),
                )
                for item in self.state.evidence.values()
            ),
        }
        raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _is_baseline_delivery_path(self, path: str) -> bool:
        return is_explicit_contract_delivery(
            path,
            self.state.contract,
            workdir=self.state.workdir,
            snapshot=self.snapshot,
            normalize=self.tool_context.path_policy.normalize,
        )

    def _refresh_delivery_grades(self) -> None:
        """Align DeliveryItem.graded with alias-aware contract resolution."""
        if not self.state.contract.deliverables:
            return
        for item in self.state.deliveries.values():
            item.graded = self._is_baseline_delivery_path(item.path)

    def _has_changed_artifact(self) -> bool:
        for path, item in self.state.deliveries.items():
            if not self._is_baseline_delivery_path(path):
                continue
            if item.status not in {"written", "packaged", "verified"} or not (item.size or 0):
                continue
            initial = self.snapshot.initial_hashes.get(path) if self.snapshot is not None else None
            if initial is None or item.sha256 != initial[1]:
                return True
        return False

    def _effect_probe_roots(self) -> list[str]:
        if self.snapshot is None:
            return []
        return [
            root
            for root in self.snapshot.writable_roots
            if root in {"/app/output", "/.apps_data"}
        ]

    def _feasibility_pending(self) -> bool:
        if not self.settings.solver_loop_enabled:
            return False
        ledger = ConstraintLedger(self.state)
        # Feasibility remains active until runtime evidence passes, even when the
        # model has already marked every hard requirement satisfied.
        return bool(ledger.hard_requirements())

    def _solver_notice(self) -> str:
        ledger = ConstraintLedger(self.state)
        violated = ledger.violated()
        if violated:
            return _FEASIBILITY_REPAIR_NOTICE.format(
                violated=", ".join(item.id for item in violated)
            )
        pending = ledger.pending()
        details = "; ".join(
            f"{item.id}: {item.acceptance_test or item.statement}" for item in pending
        )
        return _FEASIBILITY_NOTICE.format(pending=details)

    async def _feasibility_evidence_blockers(self) -> list[str]:
        """Re-read deliveries and require current deterministic evidence."""
        self._refresh_delivery_grades()
        blockers: list[str] = []
        for item in list(self.state.graded_deliveries()):
            try:
                await refresh_delivery_metadata(item.path, self.tool_context)
            except TaskCancelled:
                raise
            except Exception as exc:
                blockers.append(
                    f"Delivery {item.path} could not be re-read ({type(exc).__name__})"
                )
        if blockers:
            return blockers
        if not self._has_changed_artifact():
            blockers.append("No non-empty declared deliverable has been verified")
        ledger = ConstraintLedger(self.state)
        if not ledger.all_resolved():
            blockers.extend(
                ledger.blockers()
                or ["Hard requirement evidence is stale or incomplete"]
            )
        issues = DeterministicVerifier().run(self.state, final=True)
        errors = [issue for issue in issues if issue.severity == "error"]
        if errors:
            blockers.append("Deterministic errors: " + format_issues(errors)[:1200])
        container_issues = await self._gate.check(self.state, self.tool_context, self.snapshot)
        container_errors = [issue for issue in container_issues if issue.severity == "error"]
        if container_errors:
            blockers.append("Container gate errors: " + format_issues(container_errors)[:1200])
        return list(dict.fromkeys(blockers))

    async def _verify_baseline_write(
        self, call: ToolCall, result: ToolResult
    ) -> tuple[bool, str]:
        path = str(result.metadata.get("path") or call.arguments.get("path") or "")
        if not path:
            return False, "write returned no artifact path"
        if not result.ok:
            return False, "write tool reported failure"
        if not self._is_baseline_delivery_path(path):
            return False, "written path is not a declared contract deliverable"
        try:
            metadata = await refresh_delivery_metadata(path, self.tool_context)
        except TaskCancelled:
            raise
        except Exception as exc:
            return False, f"written artifact could not be re-read ({type(exc).__name__})"
        if int(metadata.get("size") or 0) <= 0:
            return False, "written artifact is empty"
        artifact = metadata.get("artifact") or {}
        if artifact.get("status") == "failed":
            return False, "written artifact could not be parsed"
        initial = self.snapshot.initial_hashes.get(path) if self.snapshot is not None else None
        if initial is not None and str(metadata.get("sha256", "")) == initial[1]:
            return False, "written artifact is unchanged from the bootstrap baseline"
        result.metadata.update(metadata)
        return True, ""

    def _delivery_path_candidates(self, path: str) -> list[str]:
        return delivery_path_candidates(
            path,
            workdir=self.state.workdir,
            snapshot=self.snapshot,
            normalize=self.tool_context.path_policy.normalize,
        )

    async def _resolve_delivery(self, path: str) -> tuple[str, dict[str, Any]] | None:
        for candidate in self._delivery_path_candidates(path):
            try:
                metadata = await refresh_delivery_metadata(candidate, self.tool_context)
            except TaskCancelled:
                raise
            except Exception:
                continue
            return candidate, metadata
        return None

    async def _execute_loop(
        self, *, prompt_name: str = "execution", phase_context: str = ""
    ) -> str:
        prompt = load_prompt(prompt_name)
        if phase_context:
            prompt = f"{prompt}\n\n{phase_context}"
        last_text = ""
        self._output_recoveries = 0
        transport_timeouts = 0
        no_progress_turns = 0
        optimize_turns = 0
        zero_tool_length_turns = 0
        focused_recovery_pending = False
        last_snapshot: str | None = None
        execute_started_at = asyncio.get_running_loop().time()
        baseline_deadlines_enabled = self.settings.baseline_deadline_enabled
        first_artifact_deadline = (
            execute_started_at + self.settings.first_artifact_timeout_sec
            if baseline_deadlines_enabled
            else None
        )
        first_action_deadline = (
            execute_started_at + self.settings.first_action_timeout_sec
            if baseline_deadlines_enabled
            else None
        )
        first_action_recovery_used = False
        baseline_created = self._has_changed_artifact()
        first_action_done = baseline_created
        if not baseline_created:
            execute_mode = "baseline"
        elif self._feasibility_pending():
            execute_mode = "feasibility"
        else:
            execute_mode = "optimize"
        self.observer.audit_event(
            "execute.mode_changed",
            mode=execute_mode,
            baseline_created=baseline_created,
        )
        while (
            self.model_calls < self.settings.max_model_calls
            and self.tool_calls < self.settings.max_tool_calls
        ):
            self.budget.ensure_soft_active()
            elapsed = asyncio.get_running_loop().time() - execute_started_at
            now = asyncio.get_running_loop().time()
            if (
                baseline_deadlines_enabled
                and not baseline_created
                and not first_action_done
                and first_action_deadline is not None
                and now >= first_action_deadline
            ):
                if not first_action_recovery_used:
                    first_action_recovery_used = True
                    first_action_deadline = now + self.settings.first_action_recovery_sec
                    self.state.archive.append(
                        {"role": "user", "content": _FIRST_ACTION_NOTICE}
                    )
                    self.observer.audit_event(
                        "execute.first_action_recovery",
                        elapsed_sec=elapsed,
                        recovery_sec=self.settings.first_action_recovery_sec,
                        model_calls=self.model_calls,
                        tool_calls=self.tool_calls,
                    )
                else:
                    self.observer.audit_event(
                        "execute.first_action_timeout",
                        elapsed_sec=elapsed,
                        model_calls=self.model_calls,
                        tool_calls=self.tool_calls,
                    )
                    return (
                        "First-action deadline reached before any tool executed; "
                        "stop and organize existing results"
                    )
            if (
                baseline_deadlines_enabled
                and not baseline_created
                and first_artifact_deadline is not None
                and elapsed >= self.settings.first_artifact_timeout_sec
            ):
                self.observer.audit_event(
                    "execute.first_artifact_timeout",
                    elapsed_sec=elapsed,
                    model_calls=self.model_calls,
                    tool_calls=self.tool_calls,
                )
                return (
                    "First artifact deadline reached before a verified workspace change; "
                    "stop and organize existing results"
                )
            if (
                baseline_deadlines_enabled
                and not baseline_created
                and elapsed >= self.settings.execute_baseline_timeout_sec
            ):
                self.observer.audit_event(
                    "execute.baseline_timeout",
                    elapsed_sec=asyncio.get_running_loop().time() - execute_started_at,
                    model_calls=self.model_calls,
                    tool_calls=self.tool_calls,
                )
                return (
                    "Baseline deadline reached before a concrete write or command action; "
                    "stop and organize existing results"
                )
            snapshot = self._progress_fingerprint()
            if last_snapshot is not None and snapshot == last_snapshot:
                no_progress_turns += 1
                if no_progress_turns >= self.settings.max_no_progress_turns:
                    self.observer.audit_event(
                        "execute.no_progress_detected",
                        turns=no_progress_turns,
                        snapshot=snapshot[:12],
                    )
                    return (
                        last_text
                        or "No new progress for consecutive rounds; stop and organize results"
                    )
            else:
                no_progress_turns = 0
            last_snapshot = snapshot
            self.registry.unregister_prefix("mcp__")
            register_exposed_mcp_tools(self.registry, self.tool_context)
            tools = [
                tool
                for tool in self.registry.schemas()
                if self.mcp.has_tools
                or not tool.get("function", {}).get("name", "").startswith("mcp_")
            ]
            request_prompt = prompt
            if execute_mode == "feasibility":
                ledger = ConstraintLedger(self.state)
                if ledger.all_resolved():
                    blockers = await self._feasibility_evidence_blockers()
                    if not blockers:
                        self.observer.audit_event(
                            "execute.feasibility_completed",
                            summary=jsonable(ledger.summary()),
                            runtime_evidence="passed",
                        )
                        if self.state.contract.soft_objectives:
                            execute_mode = "optimize"
                            self.observer.audit_event(
                                "execute.mode_changed",
                                mode=execute_mode,
                                baseline_created=True,
                            )
                        else:
                            self.observer.audit_event(
                                "execute.mode_changed",
                                mode="verify",
                                baseline_created=True,
                                next_stage="verify",
                            )
                            return (
                                "Feasibility complete; hard constraints and deliverables verified"
                            )
                    request_prompt = (
                        f"{request_prompt}\n\n"
                        + _FEASIBILITY_EVIDENCE_NOTICE.format(blockers="\n- ".join(blockers))
                    )
                    self.observer.audit_event(
                        "execute.feasibility_evidence_blocked",
                        blockers=blockers,
                    )
                else:
                    request_prompt = f"{request_prompt}\n\n{self._solver_notice()}"
            if not baseline_created:
                tools = [
                    tool
                    for tool in tools
                    if tool.get("function", {}).get("name") in _BASELINE_ACTION_TOOLS
                ]
                request_prompt = f"{prompt}\n\n{_BASELINE_ACTION_NOTICE}"
            if execute_mode == "optimize":
                if optimize_turns >= self.settings.max_optimize_turns:
                    self.observer.audit_event(
                        "execute.optimize_budget_reached",
                        turns=optimize_turns,
                        max_turns=self.settings.max_optimize_turns,
                    )
                    return last_text or (
                        "Optimize turn budget reached; stop and organize existing results"
                    )
                optimize_turns += 1
            try:
                if focused_recovery_pending:
                    messages = [
                        {
                            "role": "system",
                            "content": self.context_builder.system_prompt(tools),
                        },
                        {
                            "role": "user",
                            "content": (
                                f"{_FOCUSED_RECOVERY_NOTICE}\n\n"
                                f"Current phase instruction:\n{request_prompt}\n\n"
                                f"Original task:\n{self.state.instruction}\n\n"
                                f"Current task state:\n{self.state.prompt_summary()}"
                            ),
                        },
                    ]
                    focused_recovery_pending = False
                else:
                    messages = await self.context_builder.build_async(
                        self.state,
                        self.budget,
                        request_prompt,
                        tools=tools,
                        cancel_event=self.transport.cancelled,
                    )
            except ContextBudgetExceeded as exc:
                self.observer.audit_event(
                    "context.budget_exceeded",
                    phase=self.kernel.phase.value,
                    error=str(exc),
                )
                return last_text or str(exc)
            turn = await self.gateway.call(
                messages,
                tools,
                self.budget,
                effort=self.settings.effort_for_phase(
                    "repair" if prompt_name == "repair" else "execute"
                ),
                cancel_event=self.transport.cancelled,
                retry_timeouts=False,
                timeout_override=(
                    max(
                        0.1,
                        min(
                            deadline
                            for deadline in (
                                first_artifact_deadline,
                                *(
                                    [first_action_deadline]
                                    if not first_action_done
                                    else []
                                ),
                            )
                            if deadline is not None
                        )
                        - asyncio.get_running_loop().time(),
                    )
                    if not baseline_created and baseline_deadlines_enabled
                    else None
                ),
            )
            self.model_calls += 1
            self.context_builder.note_usage(turn.usage.input_tokens)
            await self._report_usage(turn)
            zero_tool_length = (
                turn.finish_reason in {"length", "max_tokens"} and not turn.tool_calls
            )
            if zero_tool_length:
                zero_tool_length_turns += 1
            else:
                zero_tool_length_turns = 0
            if zero_tool_length_turns >= 2:
                focused_recovery_pending = True
                zero_tool_length_turns = 0
                self.observer.audit_event(
                    "execute.focused_recovery_scheduled", turn=self.model_calls
                )
            if turn.finish_reason in {"length", "max_tokens"}:
                # Do not persist potentially unpaired tool calls from a truncated
                # assistant response. Preserve any complete visible text only.
                if turn.text:
                    self.state.archive.append({"role": "assistant", "content": turn.text})
            else:
                append_assistant_turn(self.state.archive, turn)
            if turn.text:
                last_text = turn.text

            if turn.finish_reason == "transport_timeout":
                if (
                    baseline_deadlines_enabled
                    and not baseline_created
                    and not first_action_done
                    and first_action_deadline is not None
                    and asyncio.get_running_loop().time() >= first_action_deadline
                ):
                    # Let the first-action gate emit its recovery/timeout event
                    # before the generic transport-timeout limit is considered.
                    continue
                if (
                    baseline_deadlines_enabled
                    and not baseline_created
                    and first_artifact_deadline is not None
                    and asyncio.get_running_loop().time() >= first_artifact_deadline
                ):
                    self.observer.audit_event(
                        "execute.first_artifact_timeout",
                        elapsed_sec=asyncio.get_running_loop().time() - execute_started_at,
                        model_calls=self.model_calls,
                        tool_calls=self.tool_calls,
                    )
                    return (
                        "First artifact deadline reached before a verified workspace change; "
                        "stop and organize existing results"
                    )
                transport_timeouts += 1
                self.observer.audit_event(
                    "execute.transport_timeout",
                    turn=self.model_calls,
                    timeouts=transport_timeouts,
                )
                if transport_timeouts >= self.settings.max_transport_timeouts:
                    return last_text or (
                        "Model transport timed out repeatedly; organize existing results"
                    )
                self.state.archive.append({"role": "user", "content": _TRANSPORT_TIMEOUT_NOTICE})
                continue

            # Hook 1a: reasoning soft-cap pause. Reasoning effort remains
            # unchanged; recovery only forces the next actionable tool call.
            if turn.finish_reason == "reasoning_cap":
                self._output_recoveries += 1
                if self._output_recoveries >= self.settings.max_consecutive_output_recoveries:
                    self.observer.audit_event(
                        "execute.output_recovery_limit",
                        reason=turn.finish_reason,
                        recoveries=self._output_recoveries,
                    )
                    return last_text or (
                        "Consecutive reasoning limits reached; stop and organize existing results"
                    )
                self.state.archive.append({"role": "user", "content": _REASONING_NOTICE})
                self.observer.audit_event("execute.reasoning_cap_recovery", turn=self.model_calls)
                continue
            # Hook 1: bounded recovery for truncated or over-batched output.
            if turn.finish_reason in {"length", "max_tokens", "tool_call_limit"}:
                self._output_recoveries += 1
                if self._output_recoveries >= self.settings.max_consecutive_output_recoveries:
                    self.observer.audit_event(
                        "execute.output_recovery_limit",
                        reason=turn.finish_reason,
                        recoveries=self._output_recoveries,
                    )
                    return last_text or (
                        "Consecutive output limits reached; stop and organize existing results"
                    )
                if turn.finish_reason == "tool_call_limit":
                    self.state.archive.append({"role": "user", "content": _TOOL_CALL_LIMIT_NOTICE})
                    self.observer.audit_event(
                        "execute.tool_call_limit_recovery", turn=self.model_calls
                    )
                else:
                    self.state.archive.append({"role": "user", "content": _LENGTH_NOTICE})
                    self.observer.audit_event("execute.length_recovery", turn=self.model_calls)
                continue

            if not turn.tool_calls:
                if not baseline_created:
                    self.state.archive.append({"role": "user", "content": _BASELINE_ACTION_NOTICE})
                    self.observer.audit_event(
                        "execute.baseline_action_required", turn=self.model_calls
                    )
                    continue
                if execute_mode == "feasibility":
                    ledger = ConstraintLedger(self.state)
                    self.observer.audit_event(
                        "execute.solver_stop_blocked",
                        pending=[item.id for item in ledger.pending()],
                        violated=[item.id for item in ledger.violated()],
                    )
                    continue
                # Hook 3: pre-completion gate (stop with no tools).
                reason = await self._pre_completion_check()
                if reason is not None and self._gate_interceptions < 3:
                    self._gate_interceptions += 1
                    self.state.archive.append(
                        {
                            "role": "user",
                            "content": (
                                "[Pre-completion gate] Stopped before delivery.\n"
                                f"{reason}\nContinue now: create or fix the listed deliverables, "
                                "verify them, and only stop when the gate passes."
                            ),
                        }
                    )
                    self.observer.audit_event("execute.precompletion_blocked", reason=reason[:500])
                    continue
                return turn.text or last_text or "Task finished but the model provided no summary"

            self._output_recoveries = 0
            if not baseline_created and any(
                call.name not in _BASELINE_ACTION_TOOLS for call in turn.tool_calls
            ):
                blocked = turn.tool_calls
                self.tool_calls += len(blocked)
                append_skipped_tool_results(
                    self.state.archive,
                    blocked,
                    "Baseline mode only accepts write_file, run_command, or run_python; "
                    "produce a concrete artifact",
                )
                self.observer.audit_event(
                    "execute.baseline_action_rejected",
                    turn=self.model_calls,
                    tools=[call.name for call in blocked],
                )
                continue
            budget_remaining = self.settings.max_tool_calls - self.tool_calls
            executable_limit = min(MAX_TOOL_CALLS_PER_TURN, max(0, budget_remaining))
            executable = turn.tool_calls[:executable_limit]
            skipped = turn.tool_calls[executable_limit:]
            self.tool_calls += len(executable)
            baseline_workspace_before = (
                await self._effect_probe.fingerprint(
                    self.tool_context, self.state.workdir, self._effect_probe_roots()
                )
                if not baseline_created and executable
                else None
            )
            results = (
                await execute_tool_calls(
                    executable, self.executor, self.tool_context, self.registry
                )
                if executable
                else []
            )
            if executable:
                first_action_done = True
            if self.tool_context.mcp_pending_tools is not None:
                self.registry.unregister_prefix("mcp__")
                register_exposed_mcp_tools(self.registry, self.tool_context)
            append_tool_results_batch(self.state.archive, results)
            if not baseline_created:
                accepted: tuple[ToolCall, ToolResult] | None = None
                rejected: list[dict[str, str]] = []
                baseline_workspace_after = (
                    await self._effect_probe.fingerprint(
                        self.tool_context, self.state.workdir, self._effect_probe_roots()
                    )
                    if baseline_workspace_before is not None
                    else None
                )
                workspace_changed_paths = [
                    path
                    for path in changed_nonempty_paths(
                        baseline_workspace_before, baseline_workspace_after
                    )
                    if path != COMPUTE_ROOT and not path.startswith(COMPUTE_ROOT + "/")
                ]
                baseline_changed_paths = [
                    path
                    for path in workspace_changed_paths
                    if self._is_baseline_delivery_path(path)
                ]
                workspace_changed = bool(baseline_changed_paths)
                for call, result in zip(executable, results, strict=True):
                    reason = ""
                    if call.name == "write_file":
                        verified, reason = await self._verify_baseline_write(call, result)
                        if verified:
                            accepted = (call, result)
                    elif call.name in {"run_command", "run_python"}:
                        if not result.ok or result.metadata.get("exit_code") != 0:
                            reason = "command failed or returned non-zero exit code"
                        elif baseline_changed_paths:
                            for path in baseline_changed_paths:
                                try:
                                    metadata = await refresh_delivery_metadata(
                                        path, self.tool_context
                                    )
                                except TaskCancelled:
                                    raise
                                except Exception:
                                    continue
                                artifact = metadata.get("artifact") or {}
                                if int(metadata.get("size") or 0) <= 0:
                                    continue
                                if artifact.get("status") == "failed":
                                    continue
                                accepted = (call, result)
                                result.metadata.update(metadata)
                                result.metadata["path"] = path
                                break
                            if accepted is None:
                                reason = "changed deliverable could not be re-read or parsed"
                        else:
                            command_effect = (
                                "python_script"
                                if call.name == "run_python"
                                else classify_command(
                                    str(call.arguments.get("command", ""))
                                )
                            )
                            reason = (
                                "no non-empty declared deliverable change "
                                f"(effect={command_effect})"
                            )
                    if accepted is not None:
                        result.metadata["baseline_effect"] = "accepted"
                        break
                    result.metadata["baseline_effect"] = "rejected"
                    rejected.append({"tool": call.name, "reason": reason})
                if accepted is not None:
                    call, result = accepted
                    baseline_created = True
                    self._refresh_delivery_grades()
                    execute_mode = "feasibility" if self._feasibility_pending() else "optimize"
                    self._early_baseline_sent = True
                    elapsed = asyncio.get_running_loop().time() - execute_started_at
                    self.observer.audit_event(
                        "execute.baseline_created",
                        elapsed_sec=elapsed,
                        tool=call.name,
                        path=result.metadata.get("path", ""),
                        model_calls=self.model_calls,
                        tool_calls=self.tool_calls,
                        workspace_changed=workspace_changed,
                        changed_paths=baseline_changed_paths[:20],
                    )
                    self.observer.audit_event(
                        "execute.mode_changed",
                        mode=execute_mode,
                        baseline_created=True,
                    )
                    self.state.archive.append(
                        {"role": "user", "content": _BASELINE_CREATED_NOTICE}
                    )
                else:
                    self.observer.audit_event(
                        "execute.baseline_action_rejected",
                        turn=self.model_calls,
                        rejected=rejected,
                    )
                    self.state.archive.append(
                        {
                            "role": "user",
                            "content": (
                                f"{_BASELINE_ACTION_NOTICE} Rejected actions: {rejected}"
                            ),
                        }
                    )
            if skipped:
                append_skipped_tool_results(
                    self.state.archive,
                    skipped,
                    f"At most {MAX_TOOL_CALLS_PER_TURN} tool calls/turn, or tool budget exhausted,"
                    "please batch your calls",
                )
            if executable:
                await self._after_tool_round()
                await save_checkpoint(
                    self._checkpoints, self.state, self.observer, self.kernel.phase.value
                )

            # Hook 4: exact-repetition loop detector.
            for call, result in zip(executable, results, strict=True):
                try:
                    args_hash = hashlib.sha256(
                        json.dumps(call.arguments, sort_keys=True, ensure_ascii=False).encode()
                    ).hexdigest()[:12]
                except Exception:
                    args_hash = "unhashable"
                self._recent_calls.append((call.name, args_hash, result.ok))
            if len(self._recent_calls) > 10:
                self._recent_calls = self._recent_calls[-10:]
            if (
                not self._loop_warned
                and len(self._recent_calls) >= 3
                and self._recent_calls[-1] == self._recent_calls[-2] == self._recent_calls[-3]
                and not self._recent_calls[-1][2]
            ):
                self._loop_warned = True
                self.state.archive.append(
                    {
                        "role": "user",
                        "content": (
                            "[Loop detector] Identical failing call repeated 3 times. "
                            "Strategy: inspect paths and outputs, edit script, or inform "
                            "the model of the root cause before retrying."
                        ),
                    }
                )
                self.observer.audit_event("execute.loop_detected")
            elif (
                self._loop_warned
                and len(self._recent_calls) >= 2
                and self._recent_calls[-1] != self._recent_calls[-2]
            ):
                self._loop_warned = False

            # Hook 2: early complete baseline reminder (once).
            if (
                not self._early_baseline_sent
                and self.model_calls >= 35
                and not self.state.deliveries
            ):
                self._early_baseline_sent = True
                self.state.archive.append({"role": "user", "content": _EARLY_BASELINE_NOTICE})
                self.observer.audit_event("execute.early_baseline")

        return last_text or "Call budget reached; stop expanding and organize existing results"

    async def _verify(self) -> None:
        await self._transition(Phase.VERIFY)
        self._refresh_delivery_grades()
        await self._snapshots.backup(self.state, self.tool_context)
        self.last_issues = DeterministicVerifier().run(self.state)
        container_issues = await self._gate.check(self.state, self.tool_context, self.snapshot)
        self.last_issues = [*self.last_issues, *container_issues]
        self.observer.audit_event(
            "verification.deterministic",
            issues=[jsonable(issue) for issue in self.last_issues],
        )
        verifier = Verifier(
            self.state,
            self.gateway,
            self.registry,
            self.tool_context,
            self.settings,
            self.observer,
            self._report_usage,
        )
        model_report = await verifier.run(self.last_issues)
        verdict = parse_verdict(model_report)
        self.verification_incomplete = not verifier.completed
        self.model_needs_repair = verdict is not False if verifier.completed else False
        if self.verification_incomplete:
            self.observer.audit_event("verification.incomplete", report=model_report)
        elif verdict is None:
            self.observer.audit_event("verification.verdict_missing")
        self.state.verifier_summary = (
            f"## Deterministic checks\n{format_issues(self.last_issues)}\n\n"
            f"## Independent model verification\n{model_report}"
        )
        self.observer.audit_event(
            "verification.model_report",
            needs_repair=self._needs_repair(),
            report=model_report,
        )
        updated = ConstraintLedger(self.state).apply_verifier_report(
            model_report, self.observer
        )
        if updated:
            self.observer.audit_event("constraint.ledger_updated", count=updated)

    def _needs_repair(self) -> bool:
        if any(issue.severity == "error" for issue in self.last_issues):
            return True
        return self.model_needs_repair

    async def _repair(self) -> str:
        await self._transition(Phase.REPAIR)
        phase_context = (
            "Verification issues to repair:\n"
            f"{format_issues(self.last_issues)}\n\n"
            f"Independent verification report:\n{self.state.verifier_summary}"
        )
        return await self._execute_loop(prompt_name="repair", phase_context=phase_context)

    async def _package(self) -> list[str]:
        if self.kernel.phase != Phase.PACKAGE:
            await self._transition(Phase.PACKAGE)
        self._refresh_delivery_grades()
        blockers: list[str] = []
        invalid: list[str] = []

        def block(reason: str) -> None:
            if reason not in blockers:
                blockers.append(reason)

        def validate_resolved(path: str, metadata: dict[str, Any]) -> bool:
            current = self.state.deliveries[path]
            artifact = metadata.get("artifact") or {}
            current.size = metadata["size"]
            current.sha256 = metadata["sha256"]
            current.metadata = metadata
            if not current.graded:
                current.status = "packaged" if current.size > 0 else "written"
                return True
            if int(metadata.get("size") or 0) <= 0:
                current.status = "invalid"
                invalid.append(path)
                block(f"Empty deliverable: {path}")
                return False
            if artifact.get("status") == "failed":
                current.status = "invalid"
                invalid.append(path)
                block(f"Deliverable parse failed: {path}")
                return False
            current.status = "packaged"
            return True

        for path, item in tuple(self.state.deliveries.items()):
            resolved = await self._resolve_delivery(path)
            if resolved is None:
                item.status = "invalid"
                invalid.append(path)
                if item.graded:
                    block(f"Unavailable deliverable: {path}")
                continue
            resolved_path, metadata = resolved
            if resolved_path != path:
                self.state.deliveries.pop(path, None)
            validate_resolved(resolved_path, metadata)

        for raw in self.state.contract.deliverables:
            declared, _ = delivery_spec_parts(raw)
            if not (declared.startswith("/") or PurePosixPath(declared).suffix):
                continue
            candidates = self._delivery_path_candidates(declared)
            if any(
                candidate in self.state.deliveries
                and self.state.deliveries[candidate].graded
                and self.state.deliveries[candidate].status not in {"missing", "invalid"}
                for candidate in candidates
            ):
                continue
            resolved = await self._resolve_delivery(declared)
            if resolved is None:
                block(f"Missing contract deliverable: {declared}")
                continue
            resolved_path, metadata = resolved
            self.state.deliveries[resolved_path].graded = True
            validate_resolved(resolved_path, metadata)

        state_issues = DeterministicVerifier().run(self.state, final=True)
        container_issues = await self._gate.check(self.state, self.tool_context, self.snapshot)
        self.last_issues = [*state_issues, *container_issues]
        for issue in self.last_issues:
            if issue.severity == "error" and not issue.code.startswith("constraint_"):
                block(f"{issue.code}: {issue.message}")
        for reason in ConstraintLedger(self.state).blockers():
            block(reason)
        if self.verification_incomplete:
            block("Independent verification incomplete")
        if self.model_needs_repair:
            block("Independent verification still requires repair")

        self.state.add_evidence(
            "derived",
            "delivery-manifest",
            f"Delivery audit complete: {len(self.state.deliveries)} files, "
            f"{len(invalid)} invalid, {len(blockers)} blockers",
        )
        if blockers:
            self.observer.audit_event(
                "package.preflight_failed", invalid=invalid, blockers=blockers
            )
        self.observer.audit_event(
            "package.deliveries",
            deliveries={path: jsonable(item) for path, item in self.state.deliveries.items()},
        )
        return blockers

    def _final_summary(self, execution_summary: str) -> str:
        lines = [
            "# PLE Task Delivery Summary",
            "",
            "## Execution result",
            execution_summary.strip(),
            "",
        ]
        if self.state.verifier_summary:
            lines.extend(["## Independent verification", self.state.verifier_summary.strip(), ""])
        lines.append("## Deliveries")
        graded = self.state.graded_deliveries()
        if graded:
            for item in graded:
                size = f"{item.size} bytes" if item.size is not None else "unknown size"
                lines.append(f"- `{item.path}`: {item.status}, {size}")
            supporting = len(self.state.deliveries) - len(graded)
            if supporting:
                lines.append(f"- {supporting} supporting files tracked separately")
        else:
            lines.append("- No graded deliveries registered")
        unresolved = [
            f"{item.id}: {item.statement} ({item.verification_status})"
            for item in ConstraintLedger(self.state).pending()
        ]
        unresolved.extend(
            f"{item.id}: {item.statement} (violated)"
            for item in ConstraintLedger(self.state).violated()
        )
        if not unresolved:
            unresolved = [
                item.text for item in self.state.constraints.values() if item.status != "satisfied"
            ]
        if unresolved:
            lines.extend(["", "## Not fully verified constraints"])
            lines.extend(f"- {text}" for text in unresolved[:20])
        summary = "\n".join(lines)
        return summary[: self.settings.max_final_message_chars]

    def _fallback_summary(self, reason: str) -> str:
        self.state.final_summary = (
            f"Task converged early ({reason}). {len(self.state.deliveries)} deliveries registered;"
            "The evaluator will grade on the work done so far."
        )
        return self.state.final_summary

    async def run(self) -> str:
        self.observer.emit("task.started", session=self.state.session, workdir=self.state.workdir)
        self.observer.audit_event("task.started", envelope=self.envelope.model_dump())
        self.brief_store = TaskBriefStore(self.state)
        self.skill_store = TaskSkillStore(self.brief_store.root)
        self.tool_context.task_skills = self.skill_store
        try:
            await self._survey()
            if self.brief_store is not None:
                self.brief_store.sync()
            await self._transition(Phase.REQUIREMENTS)
            planner = PlanningAgent(
                self.state,
                self.gateway,
                self.registry,
                self.tool_context,
                self.settings,
                self.observer,
                self._report_stage_usage,
                self.budget.ensure_soft_active,
                self._report_usage,
            )
            await planner.build_contract()
            if self.brief_store is not None:
                self.brief_store.sync()

            await self._transition(Phase.PLAN)
            await planner.build_plan()
            if self.brief_store is not None:
                self.brief_store.sync()

            await self._transition(Phase.EXECUTE)
            execution_summary = await self._execute_loop()
            remaining = self.budget.remaining_sec
            can_verify = remaining is None or remaining > 30
            if self.settings.verification_enabled and can_verify:
                self.budget.use_reserved_budget()
                await self._verify()
                for _ in range(self.settings.max_repair_rounds):
                    if not self._needs_repair():
                        break
                    execution_summary = await self._repair()
                    await self._verify()
                if not self._needs_repair() and not self.verification_incomplete:
                    for step in self.state.plan:
                        if step.status == "running":
                            step.status = "done"
                            step.note = "Independent verification passed; see verifier summary."
                else:
                    for step in self.state.plan:
                        if step.status == "running":
                            step.status = "failed"
                            step.note = (
                                "Verification incomplete or still requires repair; "
                                "see verifier summary."
                            )
            else:
                await self._transition(Phase.VERIFY)
                self.state.verifier_summary = (
                    "Budget insufficient; skipped independent verification"
                )
            package_blockers = await self._package()
            if self.brief_store is not None:
                self.brief_store.sync()
            if package_blockers:
                await self._transition(Phase.ABORTED)
                summary = self._fallback_summary(
                    "Package preflight failed: " + "; ".join(package_blockers[:5])
                )
                self.observer.audit_event(
                    "task.package_blocked", blockers=package_blockers
                )
                self.outcome = "blocked"
                return summary
            await self._transition(Phase.FINALIZE)
            summary = self._final_summary(execution_summary)
            self.state.final_summary = summary
            self.observer.audit_event("task.final_summary", summary=summary)
            await self._transition(Phase.DONE)
            self.outcome = "completed"
            return summary
        except TaskCancelled:
            self.observer.audit_event("task.cancelled", reason=self.transport.cancel_reason)
            await self._transition(Phase.CANCELLED)
            self.outcome = "cancelled"
            return self._fallback_summary("Cancelled by evaluator")
        except BudgetExceeded as exc:
            self.observer.audit_event("task.budget_exceeded", error=str(exc))
            # Restore the last vetted deliverables if a repair left them broken.
            try:
                await self._snapshots.restore(self.state, self.tool_context)
            except Exception:
                pass
            if self.kernel.phase not in {Phase.CANCELLED, Phase.ABORTED, Phase.DONE}:
                try:
                    await self._transition(Phase.PACKAGE)
                    await self._package()
                except Exception:
                    pass
            self.outcome = "budget_exceeded"
            return self._fallback_summary("Time or call budget exhausted")
        except Exception as exc:
            self.observer.audit_event(
                "task.unexpected_error",
                error_type=type(exc).__name__,
                error=str(exc)[:1000],
            )
            if self.kernel.phase not in {Phase.CANCELLED, Phase.ABORTED, Phase.DONE}:
                try:
                    await self._transition(Phase.PACKAGE)
                    await self._package()
                except Exception:
                    pass
            self.outcome = "error"
            return self._fallback_summary(f"Host error {type(exc).__name__}")
        finally:
            if self.brief_store is not None:
                if self._skill_review_tasks:
                    cleanup_task = asyncio.create_task(
                        self._cleanup_after_skill_reviews(self.brief_store),
                        name=f"skill-cleanup-{self.state.session}",
                    )
                    _BACKGROUND_SKILL_TASKS.add(cleanup_task)
                    cleanup_task.add_done_callback(self._release_background_task)
                else:
                    self.brief_store.cleanup()
            if self._checkpoints is not None:
                try:
                    await asyncio.to_thread(self._checkpoints.close)
                except Exception as exc:
                    self.observer.audit_event(
                        "task.checkpoint_close_failed",
                        error=f"{type(exc).__name__}: {exc}",
                    )
