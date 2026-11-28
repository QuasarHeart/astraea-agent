"""PLE engineering agent main loop (single continuous timeline)."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
from typing import Any

from ..audit import jsonable
from ..config import Settings
from ..context import ContextBudgetExceeded, ContextBuilder, load_prompt
from ..contracts import TaskEnvelope
from ..mcp import MCPClient
from ..models import ModelGateway, profile_for
from ..observability import Observer
from ..ple import PLETransport, TaskCancelled
from ..runtime import (
    BootstrapProbe,
    Budget,
    BudgetExceeded,
    DeliverableSnapshotManager,
    DeliverableTracker,
    Phase,
    TaskKernel,
)
from ..security import RemotePathPolicy
from ..state import TaskState
from ..state.brief import TaskBriefStore
from ..state.task_skills import TaskSkillStore
from ..tools import ReadCache, ToolBudget, ToolContext, ToolExecutor
from ..tools.catalog import build_registry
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
    "via run_command, or (2) write/edit files incrementally with write_file/edit_file."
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
_BASELINE_ACTION_NOTICE = (
    "[Baseline mode] Produce the smallest runnable artifact before optimizing. "
    "Do not try to solve or optimize the whole task before the first tool call; a rough "
    "runnable baseline is preferred over a delayed perfect design. Use write_file to create "
    "a generator/check script or a baseline deliverable, or use run_command to create and "
    "verify it. Do not survey the repository, reread unchanged sources, update task state, "
    "or perform broad layout optimization in this mode."
)
_BASELINE_CREATED_NOTICE = (
    "[Baseline accepted] A concrete write or command action succeeded. Continue from that "
    "artifact: verify it, then optimize incrementally. Do not restart broad analysis."
)
_BASELINE_ACTION_TOOLS = {"write_file", "run_command"}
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
        self.context_builder = ContextBuilder(settings, self.profile)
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
        self.brief_store: TaskBriefStore | None = None
        self.last_issues: list[ValidationIssue] = []
        self.model_needs_repair = False
        self.verification_incomplete = False
        self._output_recoveries = 0
        self.snapshot: Any = None
        self._tracker = DeliverableTracker(observer)
        self._snapshots = DeliverableSnapshotManager(observer)
        self._gate = ContainerDeterministicGate(observer)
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

    def _transition(self, target: Phase) -> None:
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

    async def _report_stage_usage(self, turn: Any) -> None:
        self.model_calls += 1
        await self._report_usage(turn)

    async def _survey(self) -> None:
        # Backward-compatible alias (older runners called this survey).
        await self._bootstrap()

    async def _bootstrap(self) -> None:
        self._transition(Phase.SURVEY)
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

    def _has_changed_artifact(self) -> bool:
        for path, item in self.state.deliveries.items():
            if item.status not in {"written", "packaged", "verified"} or not (item.size or 0):
                continue
            initial = self.snapshot.initial_hashes.get(path) if self.snapshot is not None else None
            if initial is None or item.sha256 != initial[1]:
                return True
        return False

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
        last_snapshot: str | None = None
        execute_started_at = asyncio.get_running_loop().time()
        baseline_created = self._has_changed_artifact()
        execute_mode = "optimize" if baseline_created else "baseline"
        self.observer.audit_event(
            "execute.mode_changed",
            mode=execute_mode,
            baseline_created=baseline_created,
        )
        force_tool = not baseline_created
        while (
            self.model_calls < self.settings.max_model_calls
            and self.tool_calls < self.settings.max_tool_calls
        ):
            self.budget.ensure_soft_active()
            if (
                not baseline_created
                and asyncio.get_running_loop().time() - execute_started_at
                >= self.settings.execute_baseline_timeout_sec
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
            tools = self.registry.schemas()
            request_prompt = prompt
            if not baseline_created:
                tools = [
                    tool
                    for tool in tools
                    if tool.get("function", {}).get("name") in _BASELINE_ACTION_TOOLS
                ]
                request_prompt = f"{prompt}\n\n{_BASELINE_ACTION_NOTICE}"
            try:
                messages = self.context_builder.build(
                    self.state, self.budget, request_prompt, tools=tools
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
                tool_choice="required" if (force_tool or not baseline_created) and tools else None,
                retry_timeouts=False,
            )
            self.model_calls += 1
            self.context_builder.persist_projection(self.state, messages)
            self.context_builder.note_usage(turn.usage.input_tokens)
            await self._report_usage(turn)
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
                force_tool = True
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
                force_tool = True
                continue
            # Hook 1: length-truncation recovery with a hard consecutive bound.
            if turn.finish_reason in {"length", "max_tokens"}:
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
                self.state.archive.append({"role": "user", "content": _LENGTH_NOTICE})
                self.observer.audit_event("execute.length_recovery", turn=self.model_calls)
                force_tool = True
                continue

            if not turn.tool_calls:
                if not baseline_created:
                    self.state.archive.append({"role": "user", "content": _BASELINE_ACTION_NOTICE})
                    self.observer.audit_event(
                        "execute.baseline_action_required", turn=self.model_calls
                    )
                    force_tool = True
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
                    force_tool = True
                    continue
                return turn.text or last_text or "Task finished but the model provided no summary"

            self._output_recoveries = 0
            force_tool = False
            if not baseline_created and any(
                call.name not in _BASELINE_ACTION_TOOLS for call in turn.tool_calls
            ):
                blocked = turn.tool_calls
                self.tool_calls += len(blocked)
                append_skipped_tool_results(
                    self.state.archive,
                    blocked,
                    "Baseline mode only accepts write_file or run_command; "
                    "produce a concrete artifact",
                )
                self.observer.audit_event(
                    "execute.baseline_action_rejected",
                    turn=self.model_calls,
                    tools=[call.name for call in blocked],
                )
                force_tool = True
                continue
            budget_remaining = self.settings.max_tool_calls - self.tool_calls
            executable_limit = min(MAX_TOOL_CALLS_PER_TURN, max(0, budget_remaining))
            executable = turn.tool_calls[:executable_limit]
            skipped = turn.tool_calls[executable_limit:]
            self.tool_calls += len(executable)
            results = (
                await execute_tool_calls(
                    executable, self.executor, self.tool_context, self.registry
                )
                if executable
                else []
            )
            if self.tool_context.mcp_pending_tools is not None:
                self.registry.unregister_prefix("mcp__")
                register_exposed_mcp_tools(self.registry, self.tool_context)
            append_tool_results_batch(self.state.archive, results)
            if not baseline_created:
                accepted = next(
                    (
                        (call, result)
                        for call, result in zip(executable, results, strict=True)
                        if call.name in _BASELINE_ACTION_TOOLS and result.ok
                    ),
                    None,
                )
                if accepted is not None:
                    call, result = accepted
                    baseline_created = True
                    execute_mode = "optimize"
                    self._early_baseline_sent = True
                    elapsed = asyncio.get_running_loop().time() - execute_started_at
                    self.observer.audit_event(
                        "execute.baseline_created",
                        elapsed_sec=elapsed,
                        tool=call.name,
                        path=result.metadata.get("path", ""),
                        model_calls=self.model_calls,
                        tool_calls=self.tool_calls,
                    )
                    self.observer.audit_event(
                        "execute.mode_changed",
                        mode=execute_mode,
                        baseline_created=True,
                    )
                    self.state.archive.append(
                        {"role": "user", "content": _BASELINE_CREATED_NOTICE}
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
        self._transition(Phase.VERIFY)
        await self._snapshots.backup(self.state, self.tool_context)
        self.last_issues = DeterministicVerifier().run(self.state)
        container_issues = await self._gate.check(self.state, self.tool_context)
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

    def _needs_repair(self) -> bool:
        if any(issue.severity == "error" for issue in self.last_issues):
            return True
        return self.model_needs_repair

    async def _repair(self) -> str:
        self._transition(Phase.REPAIR)
        phase_context = (
            "Verification issues to repair:\n"
            f"{format_issues(self.last_issues)}\n\n"
            f"Independent verification report:\n{self.state.verifier_summary}"
        )
        return await self._execute_loop(prompt_name="repair", phase_context=phase_context)

    async def _package(self) -> None:
        if self.kernel.phase != Phase.PACKAGE:
            self._transition(Phase.PACKAGE)
        for path, item in tuple(self.state.deliveries.items()):
            try:
                metadata = await refresh_delivery_metadata(path, self.tool_context)
                current = self.state.deliveries[path]
                current.status = "packaged"
                current.size = metadata["size"]
                current.sha256 = metadata["sha256"]
                current.metadata = metadata
            except TaskCancelled:
                raise
            except Exception:
                item.status = "invalid"
        self.state.add_evidence(
            "derived",
            "delivery-manifest",
            f"Delivery audit complete: {len(self.state.deliveries)} files",
        )
        self.observer.audit_event(
            "package.deliveries",
            deliveries={path: jsonable(item) for path, item in self.state.deliveries.items()},
        )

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
        if self.state.deliveries:
            for item in self.state.deliveries.values():
                size = f"{item.size} bytes" if item.size is not None else "unknown size"
                lines.append(f"- `{item.path}`: {item.status}, {size}")
        else:
            lines.append("- No deliveries registered")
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
            self._transition(Phase.REQUIREMENTS)
            planner = PlanningAgent(
                self.state,
                self.gateway,
                self.registry,
                self.tool_context,
                self.settings,
                self.observer,
                self._report_stage_usage,
                self.budget.ensure_soft_active,
            )
            await planner.build_contract()
            if self.brief_store is not None:
                self.brief_store.sync()

            self._transition(Phase.PLAN)
            await planner.build_plan()
            if self.brief_store is not None:
                self.brief_store.sync()

            self._transition(Phase.EXECUTE)
            execution_summary = await self._execute_loop()
            remaining = self.budget.soft_remaining_sec
            can_verify = remaining is None or remaining > 30
            if self.settings.verification_enabled and can_verify:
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
                self._transition(Phase.VERIFY)
                self.state.verifier_summary = (
                    "Budget insufficient; skipped independent verification"
                )
            await self._package()
            if self.brief_store is not None:
                self.brief_store.sync()
            self._transition(Phase.FINALIZE)
            summary = self._final_summary(execution_summary)
            self.state.final_summary = summary
            self.observer.audit_event("task.final_summary", summary=summary)
            self._transition(Phase.DONE)
            return summary
        except TaskCancelled:
            self.observer.audit_event("task.cancelled", reason=self.transport.cancel_reason)
            self._transition(Phase.CANCELLED)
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
                    self._transition(Phase.PACKAGE)
                    await self._package()
                except Exception:
                    pass
            return self._fallback_summary("Time or call budget exhausted")
        except Exception as exc:
            self.observer.audit_event(
                "task.unexpected_error",
                error_type=type(exc).__name__,
                error=str(exc)[:1000],
            )
            if self.kernel.phase not in {Phase.CANCELLED, Phase.ABORTED, Phase.DONE}:
                try:
                    self._transition(Phase.PACKAGE)
                    await self._package()
                except Exception:
                    pass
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
