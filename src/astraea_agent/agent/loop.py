"""PLE engineering agent main loop."""

from __future__ import annotations

import os
from typing import Any

from ..audit import jsonable
from ..config import Settings
from ..context import ContextBuilder, load_prompt
from ..contracts import TaskEnvelope, ToolCall
from ..mcp import MCPClient
from ..models import ModelGateway, profile_for
from ..observability import Observer
from ..ple import PLETransport, TaskCancelled
from ..runtime import Budget, BudgetExceeded, Phase, TaskKernel
from ..security import RemotePathPolicy
from ..state import TaskState
from ..state.brief import TaskBriefStore
from ..tools import ToolBudget, ToolContext, ToolExecutor
from ..tools.catalog import build_registry
from ..tools.workspace import refresh_delivery_metadata
from ..verification import DeterministicVerifier, ValidationIssue, format_issues
from .loop_helpers import (
    MAX_TOOL_CALLS_PER_TURN,
    append_assistant_turn,
    append_skipped_tool_results,
    append_tool_result,
    execute_tool_calls,
)
from .planning import PlanningAgent
from .verifier import Verifier, parse_verdict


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
        # Keep the same precedence as ModelGateway to avoid profile/model mismatch.
        model_name = os.environ.get("ASTRAEA_MODEL_NAME") or os.environ.get(
            "MODEL_NAME", "unknown-model"
        )
        self.profile = profile_for(model_name, settings)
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
        )
        self.model_calls = 0
        self.tool_calls = 0
        self.brief_store: TaskBriefStore | None = None
        self.last_issues: list[ValidationIssue] = []
        self.model_needs_repair = False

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

    async def _survey(self) -> None:
        self.kernel.transition(Phase.SURVEY)
        result = await self.executor.execute(
            ToolCall(
                id="survey",
                name="survey_repository",
                arguments={"path": ".", "max_depth": 4, "max_entries": 1000},
            ),
            self.tool_context,
        )
        self.state.archive.append(
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "survey",
                        "type": "function",
                        "function": {
                            "name": "survey_repository",
                            "arguments": '{"path": ".", "max_depth": 4, "max_entries": 1000}',
                        },
                    }
                ],
            }
        )
        append_tool_result(self.state.archive, result)
        self.state.add_evidence(
            "file",
            self.envelope.workdir,
            "Workspace survey complete",
            content=result.content,
            metadata={"ok": result.ok},
        )
        if self.brief_store is not None:
            self.brief_store.sync()
        if self.envelope.mcp_servers:
            try:
                await self.mcp.initialize(self.envelope.mcp_servers)
            except Exception as exc:
                self.observer.emit("mcp.initialize_failed", error=type(exc).__name__)
                await self.transport.log("MCP init failed; continuing with file and command tools")

    async def _execute_loop(self) -> str:
        prompt = load_prompt("execution")
        last_text = ""
        successful_tools = 0
        no_progress_turns = 0
        last_snapshot: tuple[int, int, int, int] | None = None
        while (
            self.model_calls < self.settings.max_model_calls
            and self.tool_calls < self.settings.max_tool_calls
        ):
            self.budget.ensure_soft_active()
            tools = self.registry.schemas()
            try:
                messages = self.context_builder.build(
                    self.state, self.budget, prompt, tools=tools
                )
            except ContextBudgetExceeded as exc:
                self.observer.audit_event(
                    "context.budget_exceeded", phase=self.kernel.phase.value, error=str(exc)
                )
                return last_text or str(exc)
            effort = "high" if self.model_calls < 3 else "medium"
            turn = await self.gateway.call(
                messages,
                tools,
                self.budget,
                effort=effort,
                cancel_event=self.transport.cancelled,
            )
            self.model_calls += 1
            self.context_builder.persist_projection(self.state, messages)
            self.context_builder.note_usage(turn.usage.input_tokens)
            await self._report_usage(turn)
            if turn.finish_reason in {"length", "max_tokens"}:
                if turn.text:
                    self.state.archive.append({"role": "assistant", "content": turn.text})
            else:
                append_assistant_turn(self.state.archive, turn)
            if turn.text:
                last_text = turn.text
            if not turn.tool_calls:
                return turn.text or last_text or "Task finished but the model provided no summary"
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
            for call, result in zip(executable, results, strict=True):
                append_tool_result(self.state.archive, result)
                if result.ok:
                    successful_tools += 1
                if call.name == "record_lesson" and self.brief_store is not None:
                    self.brief_store.sync()
            if skipped:
                append_skipped_tool_results(
                    self.state.archive,
                    skipped,
                    f"At most {MAX_TOOL_CALLS_PER_TURN} tool calls/turn, or tool budget exhausted,"
                    "please batch your calls",
                )
            # No-progress detection: converge after rounds with no successful tools
            # and no new deliveries/evidence/constraints.
            snapshot = (
                successful_tools,
                len(self.state.deliveries),
                len(self.state.evidence),
                len(self.state.constraints),
            )
            if last_snapshot is not None and snapshot == last_snapshot:
                no_progress_turns += 1
                if no_progress_turns >= self.settings.max_no_progress_turns:
                    self.observer.audit_event(
                        "execute.no_progress_detected",
                        turns=no_progress_turns,
                        snapshot=list(snapshot),
                    )
                    return (
                        last_text
                        or "No new progress for consecutive rounds; stop and organize results"
                    )
            else:
                no_progress_turns = 0
            last_snapshot = snapshot
        return last_text or "Call budget reached; stop expanding and organize existing results"

    async def _verify(self) -> None:
        self.kernel.transition(Phase.VERIFY)
        self.last_issues = DeterministicVerifier().run(self.state)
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
        # No verdict must not default to pass: treat as needs-repair,
        # bounded by the repair-round cap.
        self.model_needs_repair = verdict is not False
        if verdict is None:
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
        self.kernel.transition(Phase.REPAIR)
        self.state.archive.append(
            {
                "role": "user",
                "content": (
                    "Fix these verification issues, preserving satisfied hard constraints:\n"
                    f"{format_issues(self.last_issues)}\n\n"
                    f"Verification report:\n{self.state.verifier_summary}"
                ),
            }
        )
        self.kernel.transition(Phase.EXECUTE)
        return await self._execute_loop()

    async def _package(self) -> None:
        if self.kernel.phase != Phase.PACKAGE:
            self.kernel.transition(Phase.PACKAGE)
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
                lines.append(f"- `{item.path}`：{item.status}，{size}")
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
        try:
            await self._survey()
            self.kernel.transition(Phase.CONTRACT)
            planner = PlanningAgent(
                self.state,
                self.gateway,
                self.registry,
                self.tool_context,
                self.settings,
                self.observer,
                self._report_usage,
            )
            await planner.build_contract()
            if self.brief_store is not None:
                self.brief_store.sync()
            self.kernel.transition(Phase.PLAN)
            await planner.build_plan()
            if self.brief_store is not None:
                self.brief_store.sync()
            self.kernel.transition(Phase.EXECUTE)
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
            else:
                self.kernel.transition(Phase.VERIFY)
                self.state.verifier_summary = (
                    "Budget insufficient; skipped independent verification"
                )
            await self._package()
            if self.brief_store is not None:
                self.brief_store.sync()
            self.kernel.transition(Phase.FINALIZE)
            summary = self._final_summary(execution_summary)
            self.state.final_summary = summary
            self.observer.audit_event("task.final_summary", summary=summary)
            self.kernel.transition(Phase.DONE)
            return summary
        except TaskCancelled:
            self.observer.audit_event("task.cancelled", reason=self.transport.cancel_reason)
            self.kernel.transition(Phase.CANCELLED)
            return self._fallback_summary("Cancelled by evaluator")
        except BudgetExceeded as exc:
            self.observer.audit_event("task.budget_exceeded", error=str(exc))
            if self.kernel.phase not in {Phase.CANCELLED, Phase.ABORTED, Phase.DONE}:
                try:
                    self.kernel.transition(Phase.PACKAGE)
                    await self._package()
                except Exception:
                    pass
            return self._fallback_summary("Time or call budget exhausted")
        except Exception as exc:
            # Generic fallback: package existing deliveries, return degraded summary
            # instead of erroring the whole task.
            self.observer.audit_event(
                "task.unexpected_error",
                error_type=type(exc).__name__,
                error=str(exc)[:1000],
            )
            if self.kernel.phase not in {Phase.CANCELLED, Phase.ABORTED, Phase.DONE}:
                try:
                    self.kernel.transition(Phase.PACKAGE)
                    await self._package()
                except Exception:
                    pass
            return self._fallback_summary(f"Host error {type(exc).__name__}")
        finally:
            if self.brief_store is not None:
                self.brief_store.cleanup()
