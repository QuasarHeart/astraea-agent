"""假模型与假评测端的 Agent 端到端测试。"""

from __future__ import annotations

import json

import pytest

from astraea_agent.agent import AgentRunner
from astraea_agent.config import Settings
from astraea_agent.contracts import ModelTurn, TaskEnvelope, ToolCall
from astraea_agent.models import ModelGateway, ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.runtime import Phase
from tests.fakes import FakeTransport, ScriptedModelClient


@pytest.mark.asyncio
async def test_agent_completes_engineering_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_NAME", "fake-model")
    transport = FakeTransport()
    turns = [
        ModelTurn(
            reasoning_content="Contract reasoning retained for the tool loop.",
            tool_calls=[
                ToolCall(
                    id="state-1",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [
                                {
                                    "op": "set_contract",
                                    "deliverables": ["/app/report.md"],
                                    "hard_constraints": ["报告必须包含计算结果"],
                                    "assumptions": ["输入数据有效"],
                                },
                                {
                                    "op": "upsert_requirement",
                                    "statement": "报告必须包含计算结果",
                                    "source": "/app/task.txt",
                                    "acceptance": "文件包含计算结果",
                                    "hard": True,
                                },
                                {
                                    "op": "add_standard",
                                    "code": "ENG-STD",
                                    "source": "/app/spec.md",
                                    "clause": "1.0",
                                },
                            ]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="plan-1",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [
                                {
                                    "op": "upsert_plan",
                                    "title": "生成报告",
                                    "verification": "检查文件存在",
                                }
                            ]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="write-1",
                    name="write_file",
                    arguments={
                        "path": "/app/report.md",
                        "content": "# 工程报告\n计算结果：42 kN\n",
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="ledger",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [
                                {
                                    "op": "add_evidence",
                                    "source": "/app/report.md",
                                    "summary": "Report exists and contains the calculation result.",
                                },
                                {
                                    "op": "set_requirement_status",
                                    "id": "r1",
                                    "status": "satisfied",
                                    "evidence_ids": ["e2"],
                                    "note": "Report content checked.",
                                },
                            ]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(text="已生成工程报告并完成文件检查。", finish_reason="stop"),
        ModelTurn(
            text=json.dumps(
                {
                    "verdict": "PASS",
                    "summary": "报告存在且包含计算结果。",
                    "findings": [],
                },
                ensure_ascii=False,
            ),
            finish_reason="stop",
        ),
    ]
    client = ScriptedModelClient(turns)
    settings = Settings(
        verification_enabled=True,
        max_repair_rounds=0,
        reasoning_effort="max",
        execute_reasoning_effort="high",
        verify_reasoning_effort="medium",
    )
    observer = Observer()
    gateway = ModelGateway(
        settings,
        ModelProfile(supports_reasoning_effort=True, reasoning_passback=True),
        observer,
        client,
    )
    envelope = TaskEnvelope(
        session="session-test",
        instruction="请生成包含计算结果的工程报告",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)

    summary = await runner.run()

    assert runner.kernel.phase == Phase.DONE
    assert transport.files["/app/report.md"].decode().startswith("# 工程报告")
    assert runner.state.deliveries["/app/report.md"].status == "packaged"
    assert "报告存在且包含计算结果" in summary
    assert len(client.calls) == 6
    assert "Contract reasoning retained for the tool loop." in json.dumps(
        runner.state.archive, ensure_ascii=False
    )
    assert json.dumps(runner.state.archive, ensure_ascii=False).count(
        "Contract reasoning retained for the tool loop."
    ) == 1
    assert "task contract" in client.calls[0]["messages"][1]["content"]
    assert "bounded, evidence-led plan" in client.calls[1]["messages"][1]["content"]
    assert "Contract reasoning retained for the tool loop." in json.dumps(
        client.calls[1]["messages"], ensure_ascii=False
    )
    execution_messages = json.dumps(client.calls[2]["messages"], ensure_ascii=False)
    assert "Execute the approved task plan" in execution_messages
    assert "[Baseline mode]" in execution_messages
    execution_tools = {item["function"]["name"] for item in client.calls[2]["tools"]}
    assert execution_tools == {"write_file", "run_command", "run_python"}
    assert "tool_choice" not in client.calls[2]
    assert client.calls[0]["reasoning_effort"] == "max"
    assert client.calls[1]["reasoning_effort"] == "max"
    assert [call["reasoning_effort"] for call in client.calls[2:5]] == ["high", "high", "high"]
    assert client.calls[-1]["reasoning_effort"] == "medium"
    assert "independent execution-armed reviewer" in json.dumps(
        client.calls[-1]["messages"], ensure_ascii=False
    )
    assert "manage_workboard" not in runner.registry.names()
    assert all(
        "manage_workboard" not in {tool["function"]["name"] for tool in call["tools"]}
        for call in client.calls
    )
    assert runner.state.current_phase == "done"
    assert runner.state.phase_status["requirements"] == "done"
    assert runner.state.phase_status["plan"] == "done"
    assert runner.state.plan[0].status == "done"
    contract_tools = {item["function"]["name"] for item in client.calls[0]["tools"]}
    planning_tools = {item["function"]["name"] for item in client.calls[1]["tools"]}
    assert "read_file" in contract_tools and "write_file" not in contract_tools
    assert "read_file" in planning_tools and "run_command" not in planning_tools
    assert "manage_workboard" not in contract_tools | planning_tools
    verifier_messages = json.dumps(client.calls[-1]["messages"], ensure_ascii=False)
    assert "已生成工程报告并完成文件检查" not in verifier_messages

    call_ids = {
        call["id"] for message in runner.state.archive for call in message.get("tool_calls", [])
    }
    result_ids = {
        message["tool_call_id"] for message in runner.state.archive if message.get("role") == "tool"
    }
    assert call_ids == result_ids


@pytest.mark.asyncio
async def test_execute_baseline_mode_rejects_survey_then_accepts_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MODEL_NAME", "fake-model")
    transport = FakeTransport()
    turns = [
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="req",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [
                                {"op": "set_contract", "deliverables": ["/app/report.md"]},
                                {
                                    "op": "upsert_requirement",
                                    "statement": "生成工程报告",
                                },
                            ]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="plan",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [{"op": "upsert_plan", "title": "生成报告"}]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(id="survey", name="survey_repository", arguments={"path": "/app"})
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="write",
                    name="write_file",
                    arguments={"path": "/app/report.md", "content": "# 报告\n"},
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="ledger-baseline",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [
                                {
                                    "op": "add_evidence",
                                    "source": "/app/report.md",
                                    "summary": "Report exists.",
                                },
                                {
                                    "op": "set_requirement_status",
                                    "id": "r1",
                                    "status": "satisfied",
                                    "evidence_ids": ["e2"],
                                },
                            ]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(text="完成", finish_reason="stop"),
        ModelTurn(
            text=json.dumps({"verdict": "PASS", "summary": "通过", "findings": []}),
            finish_reason="stop",
        ),
    ]
    client = ScriptedModelClient(turns)
    settings = Settings(verification_enabled=True, max_repair_rounds=0)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
    envelope = TaskEnvelope(
        session="session-baseline",
        instruction="请生成工程报告",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)

    await runner.run()

    assert len(client.calls) == 7
    assert {item["function"]["name"] for item in client.calls[2]["tools"]} == {
        "write_file",
        "run_command",
        "run_python",
    }
    assert {item["function"]["name"] for item in client.calls[3]["tools"]} == {
        "write_file",
        "run_command",
        "run_python",
    }
    assert "read_file" in {item["function"]["name"] for item in client.calls[4]["tools"]}
    archive = json.dumps(runner.state.archive, ensure_ascii=False)
    assert "Baseline mode only accepts write_file, run_command, or run_python" in archive
    assert "[Baseline accepted]" in archive


@pytest.mark.asyncio
async def test_agent_runner_honors_gateway_effort_across_all_phases(monkeypatch) -> None:
    monkeypatch.setenv("ASTRAEA_MODEL_NAME", "deepseek-flash")
    transport = FakeTransport()
    turns = [
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="req-1",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [
                                {"op": "set_contract", "deliverables": ["/app/report.md"]},
                                {"op": "upsert_requirement", "statement": "生成工程报告"},
                            ]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="plan-1",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [{"op": "upsert_plan", "title": "生成报告"}]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="write-1",
                    name="write_file",
                    arguments={"path": "/app/report.md", "content": "# 报告\n"},
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(
            tool_calls=[
                ToolCall(
                    id="ledger-effort",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "operations": [
                                {
                                    "op": "add_evidence",
                                    "source": "/app/report.md",
                                    "summary": "Report exists.",
                                },
                                {
                                    "op": "set_requirement_status",
                                    "id": "r1",
                                    "status": "satisfied",
                                    "evidence_ids": ["e2"],
                                },
                            ]
                        }
                    },
                )
            ],
            finish_reason="tool_calls",
        ),
        ModelTurn(text="完成", finish_reason="stop"),
        ModelTurn(
            text=json.dumps(
                {"verdict": "PASS", "summary": "通过", "findings": []}
            ),
            finish_reason="stop",
        ),
    ]
    client = ScriptedModelClient(turns)
    settings = Settings(verification_enabled=True, max_repair_rounds=0, reasoning_effort="low")
    observer = Observer()
    profile = ModelProfile(default_effort="low", supports_reasoning_effort=True)
    gateway = ModelGateway(settings, profile, observer, client)
    envelope = TaskEnvelope(
        session="session-effort",
        instruction="请生成工程报告",
        workdir="/app",
        limits={"agent_timeout_sec": 3600, "exec_timeout_sec": 600},
        mcp_servers=[],
    )
    runner = AgentRunner(envelope, transport, settings, observer, gateway)
    await runner.run()

    efforts = [call.get("reasoning_effort") for call in client.calls]
    assert efforts == ["low", "low", "low", "low", "low", "low"]
