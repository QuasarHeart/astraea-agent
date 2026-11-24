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
            tool_calls=[
                ToolCall(
                    id="state-1",
                    name="update_task_state",
                    arguments={
                        "update": {
                            "contract": {
                                "deliverables": ["/app/report.md"],
                                "hard_constraints": ["报告必须包含计算结果"],
                                "assumptions": ["输入数据有效"],
                            },
                            "requirements": [
                                {
                                    "title": "报告内容",
                                    "statement": "报告必须包含计算结果",
                                    "source": "/app/task.txt",
                                    "revision": "R1",
                                    "status": "active",
                                    "acceptance_test": "文件包含计算结果",
                                }
                            ],
                            "standards": [
                                {
                                    "code": "ENG-STD",
                                    "title": "工程报告标准",
                                    "edition": "2024",
                                    "clause": "1.0",
                                    "source": "/app/spec.md",
                                }
                            ],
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
                            "plan": [
                                {"title": "生成报告", "verification": "检查文件存在"}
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
        ModelTurn(text="已生成工程报告并完成文件检查。", finish_reason="stop"),
        ModelTurn(text="独立验证通过：报告存在且包含计算结果。", finish_reason="stop"),
    ]
    client = ScriptedModelClient(turns)
    settings = Settings(verification_enabled=True, max_repair_rounds=0)
    observer = Observer()
    gateway = ModelGateway(settings, ModelProfile(), observer, client)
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
    assert runner.state.deliveries["/app/report.md"].status == "verified"
    assert "独立验证通过" in summary
    assert len(client.calls) == 5
    verifier_messages = json.dumps(client.calls[-1]["messages"], ensure_ascii=False)
    assert "已生成工程报告并完成文件检查" not in verifier_messages

    call_ids = {
        call["id"]
        for message in runner.state.archive
        for call in message.get("tool_calls", [])
    }
    result_ids = {
        message["tool_call_id"]
        for message in runner.state.archive
        if message.get("role") == "tool"
    }
    assert call_ids == result_ids
