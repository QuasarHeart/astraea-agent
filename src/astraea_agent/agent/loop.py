"""PLE 工程 Agent 主闭环。"""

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
from .loop_helpers import append_assistant_turn, append_tool_result
from .planning import PlanningAgent
from .verifier import Verifier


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
        self.profile = profile_for(os.environ.get("MODEL_NAME", "unknown-model"), settings)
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
            "工作区勘察完成",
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
                await self.transport.log("MCP 初始化失败，继续使用文件与命令工具")

    async def _execute_loop(self) -> str:
        prompt = load_prompt("execution")
        last_text = ""
        while (
            self.model_calls < self.settings.max_model_calls
            and self.tool_calls < self.settings.max_tool_calls
        ):
            self.budget.ensure_soft_active()
            messages = self.context_builder.build(self.state, self.budget, prompt)
            effort = "high" if self.model_calls < 3 else "medium"
            turn = await self.gateway.call(
                messages,
                self.registry.schemas(),
                self.budget,
                effort=effort,
                cancel_event=self.transport.cancelled,
            )
            self.model_calls += 1
            await self._report_usage(turn)
            append_assistant_turn(self.state.archive, turn)
            if turn.text:
                last_text = turn.text
            if not turn.tool_calls:
                return turn.text or last_text or "任务执行结束，但模型未提供摘要"
            for call in turn.tool_calls[:20]:
                if self.tool_calls >= self.settings.max_tool_calls:
                    break
                self.tool_calls += 1
                result = await self.executor.execute(call, self.tool_context)
                append_tool_result(self.state.archive, result)
                if call.name == "record_lesson" and self.brief_store is not None:
                    self.brief_store.sync()
        return last_text or "已达到调用预算，停止扩展并整理已有成果"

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
        self.state.verifier_summary = (
            f"## 确定性检查\n{format_issues(self.last_issues)}\n\n"
            f"## 独立模型验证\n{model_report}"
        )
        self.observer.audit_event(
            "verification.model_report",
            needs_repair=self._needs_repair(),
            report=model_report,
        )

    def _needs_repair(self) -> bool:
        if any(issue.severity == "error" for issue in self.last_issues):
            return True
        report = self.state.verifier_summary.lower()
        return any(marker in report for marker in ("violated", "未满足", "不通过", "failed"))

    async def _repair(self) -> str:
        self.kernel.transition(Phase.REPAIR)
        self.state.archive.append(
            {
                "role": "user",
                "content": (
                    "请修复以下验证问题，保留已满足的硬约束：\n"
                    f"{format_issues(self.last_issues)}\n\n"
                    f"验证报告：\n{self.state.verifier_summary}"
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
                current.status = "verified"
                current.size = metadata["size"]
                current.sha256 = metadata["sha256"]
                current.metadata = metadata
            except Exception:
                item.status = "invalid"
        self.state.add_evidence(
            "derived",
            "delivery-manifest",
            f"交付审计完成，共 {len(self.state.deliveries)} 个文件",
        )
        self.observer.audit_event(
            "package.deliveries",
            deliveries={
                path: jsonable(item) for path, item in self.state.deliveries.items()
            },
        )

    def _final_summary(self, execution_summary: str) -> str:
        lines = ["# PLE 任务交付摘要", "", "## 执行结果", execution_summary.strip(), ""]
        if self.state.verifier_summary:
            lines.extend(["## 独立验证", self.state.verifier_summary.strip(), ""])
        lines.append("## 交付文件")
        if self.state.deliveries:
            for item in self.state.deliveries.values():
                size = f"{item.size} bytes" if item.size is not None else "大小未知"
                lines.append(f"- `{item.path}`：{item.status}，{size}")
        else:
            lines.append("- 未登记交付文件")
        unresolved = [
            item.text for item in self.state.constraints.values() if item.status != "satisfied"
        ]
        if unresolved:
            lines.extend(["", "## 未完全验证的约束"])
            lines.extend(f"- {text}" for text in unresolved[:20])
        summary = "\n".join(lines)
        return summary[: self.settings.max_final_message_chars]

    def _fallback_summary(self, reason: str) -> str:
        self.state.final_summary = (
            f"任务因 {reason} 提前收敛。已登记 {len(self.state.deliveries)} 个交付文件；"
            "评测端将按已有成果评分。"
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
                self.state.verifier_summary = "预算不足，跳过独立验证"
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
            return self._fallback_summary("评测端取消")
        except BudgetExceeded as exc:
            self.observer.audit_event("task.budget_exceeded", error=str(exc))
            if self.kernel.phase not in {Phase.CANCELLED, Phase.ABORTED, Phase.DONE}:
                try:
                    self.kernel.transition(Phase.PACKAGE)
                    await self._package()
                except Exception:
                    pass
            return self._fallback_summary("时间或调用预算耗尽")
        finally:
            if self.brief_store is not None:
                self.brief_store.cleanup()
