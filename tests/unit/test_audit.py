"""完整审计日志、脱敏和工具轨迹测试。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from astraea_agent.audit import AuditLogger
from astraea_agent.config import Settings, load_settings
from astraea_agent.contracts import ModelTurn, ToolCall
from astraea_agent.models import ModelGateway, ModelProfile
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.tools import ToolBudget, ToolDefinition, ToolExecutor, ToolRegistry
from tests.fakes import ScriptedModelClient


def _records(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_audit_disabled_does_not_create_file(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    AuditLogger("run", enabled=False, path=path).event("test", value="secret")
    assert not path.exists()


def test_audit_redacts_secrets_but_preserves_token_counts(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    logger = AuditLogger("run", enabled=True, path=path)
    logger.event(
        "model.request",
        api_key="sk-supersecret123",
        headers={"Authorization": "Bearer hidden-token"},
        input_tokens=123,
        message="调用 sk-anothersecret456 完成",
    )
    logger.flush()

    text = path.read_text(encoding="utf-8")
    record = json.loads(text)
    assert "sk-supersecret123" not in text
    assert "hidden-token" not in text
    assert "sk-anothersecret456" not in text
    assert record["data"]["input_tokens"] == 123
    assert record["data"]["api_key"] == "[REDACTED]"
    assert record["seq"] == 1


def test_audit_switch_is_loaded_from_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASTRAEA_AUDIT", "1")
    monkeypatch.setenv("ASTRAEA_AUDIT_RAW_STREAM", "true")
    settings = load_settings(tmp_path / "missing.toml")
    assert settings.audit_enabled
    assert settings.audit_raw_stream


@pytest.mark.asyncio
async def test_model_request_and_response_are_audited(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    observer = Observer(audit_enabled=True, audit_path=path)
    turn = ModelTurn(
        text="完整响应",
        tool_calls=[ToolCall(id="call-1", name="read_file", arguments={"path": "/app/a"})],
        finish_reason="tool_calls",
    )
    gateway = ModelGateway(Settings(), ModelProfile(), observer, ScriptedModelClient([turn]))

    await gateway.call([{"role": "user", "content": "完整 prompt"}], [], Budget(60))
    observer.audit.flush()

    events = [record["event"] for record in _records(path)]
    assert "model.request" in events
    assert "model.response" in events
    request = next(
        record["data"] for record in _records(path) if record["event"] == "model.request"
    )
    response = next(
        record["data"] for record in _records(path) if record["event"] == "model.response"
    )
    assert request["request"]["messages"][0]["content"] == "完整 prompt"
    assert response["response"]["text"] == "完整响应"
    assert response["response"]["tool_calls"][0]["arguments"] == {"path": "/app/a"}


@pytest.mark.asyncio
async def test_tool_call_and_untruncated_result_are_audited(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    observer = Observer(audit_enabled=True, audit_path=path)

    async def handler(arguments: dict[str, Any], context: Any) -> tuple[str, dict[str, Any]]:
        return arguments["text"], {"source": "test"}

    registry = ToolRegistry()
    registry.register(
        ToolDefinition(
            name="echo",
            description="回显",
            schema={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            handler=handler,
        )
    )
    context = cast(
        Any,
        SimpleNamespace(
            budget=Budget(60),
            tool_budget=ToolBudget(10),
            read_semaphore=asyncio.Semaphore(1),
            write_lock=asyncio.Lock(),
        ),
    )
    executor = ToolExecutor(registry, Settings(max_tool_output_chars=5), observer)
    result = await executor.execute(
        ToolCall(id="call-1", name="echo", arguments={"text": "abcdefghij"}), context
    )

    assert result.content.startswith("abcde")
    observer.audit.flush()
    records = _records(path)
    call = next(record["data"]["call"] for record in records if record["event"] == "tool.call")
    output = next(record["data"] for record in records if record["event"] == "tool.result")
    assert call["arguments"] == {"text": "abcdefghij"}
    assert output["raw_content"] == "abcdefghij"
    assert output["result"]["metadata"]["truncated"] is True


def test_model_request_audit_keeps_tail_and_history_hash(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    logger = AuditLogger("run", enabled=True, path=path)
    messages = [{"role": "user", "content": f"message-{index}"} for index in range(20)]
    logger.event("model.request", request={"messages": messages})
    logger.flush()
    request = _records(path)[0]["data"]["request"]
    assert request["messages_total"] == 20
    assert request["messages_omitted"] == 12
    assert len(request["messages"]) == 8
    assert request["messages"][0]["content"] == "message-12"
    assert len(request["messages_sha256"]) == 16


def test_large_tool_payload_is_archived_with_digest(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    logger = AuditLogger("run", enabled=True, path=path)
    content = "x" * 10000
    logger.event("tool.call", call={"arguments": {"content": content}})
    logger.flush()
    archived = _records(path)[0]["data"]["call"]["arguments"]["content"]
    assert archived.startswith("<archived 10000 chars sha256=")
    assert content not in archived