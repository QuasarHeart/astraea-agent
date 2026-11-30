"""工作区工具与执行管道测试。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from astraea_agent.config import Settings
from astraea_agent.contracts import ToolCall
from astraea_agent.mcp import MCPClient
from astraea_agent.observability import Observer
from astraea_agent.runtime import (
    Budget,
    BudgetExceeded,
    WorkspaceEffectProbe,
    changed_nonempty_paths,
)
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.structured import (
    StructuredOutputError,
    normalize_optional_nulls,
    strictify_tool_schema,
    validate_structured,
)
from astraea_agent.tools import ToolBudget, ToolContext, ToolExecutor
from astraea_agent.tools.catalog import build_registry
from astraea_agent.tools.registry import ToolExecutionError
from astraea_agent.tools.verification import run_verifier_command
from astraea_agent.tools.workspace import (
    READ_SCHEMA,
    STATE_SCHEMA,
    read_file,
    refresh_delivery_metadata,
    run_command,
    update_task_state,
    write_file,
)
from tests.fakes import FakeTransport


class TruncatedTransport(FakeTransport):
    async def request(self, payload: dict, timeout_sec: float | None = None) -> dict:
        if payload.get("type") == "read_file" and payload.get("path") == "/app/input.txt":
            return {
                "ok": True,
                "content_b64": "cGFydGlhbA==",
                "size": 100,
                "truncated": True,
            }
        return await super().request(payload, timeout_sec)


class FailureExecTransport(FakeTransport):
    def __init__(self, result: dict) -> None:
        super().__init__()
        self.result = result

    async def request(self, payload: dict, timeout_sec: float | None = None) -> dict:
        if payload.get("type") == "exec":
            return self.result
        return await super().request(payload, timeout_sec)


class SubprocessExecTransport:
    async def request(self, payload: dict, timeout_sec: float | None = None) -> dict:
        if payload.get("type") != "exec":
            raise AssertionError("effect probe must use exec")
        timeout = float(payload.get("timeout_sec") or timeout_sec or 30)
        process = await asyncio.to_thread(
            subprocess.run,
            shlex.split(str(payload.get("command", ""))),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return {
            "exit_code": process.returncode,
            "output": process.stdout + process.stderr,
            "truncated": False,
            "timed_out": False,
        }


def _context() -> ToolContext:
    transport = FakeTransport()
    observer = Observer()
    state = TaskState(
        session="s",
        workdir="/app",
        instruction="任务",
        contract=TaskContract(goal="任务"),
    )
    return ToolContext(
        transport=transport,
        state=state,
        budget=Budget(600),
        settings=Settings(),
        observer=observer,
        mcp=MCPClient(transport, observer),
        path_policy=RemotePathPolicy("/app"),
        exec_timeout_sec=600,
        max_output_bytes=100_000,
    )


@pytest.mark.asyncio
async def test_workspace_effect_probe_detects_real_delivery_change(tmp_path: Path) -> None:
    workdir = tmp_path / "app"
    extra_root = tmp_path / "extra"
    artifact = workdir / "files" / "task" / "submission" / "model.ifc"
    helper = extra_root / "helper.txt"
    artifact.parent.mkdir(parents=True)
    extra_root.mkdir()
    artifact.write_bytes(b"baseline")
    helper.write_text("unchanged", encoding="utf-8")
    ctx = SimpleNamespace(
        transport=SubprocessExecTransport(),
        budget=Budget(30),
    )
    probe = WorkspaceEffectProbe()

    before = await probe.fingerprint(ctx, str(workdir), [str(extra_root)])

    assert before is not None
    assert str(artifact) in before
    assert str(helper) in before

    artifact.write_bytes(b"updated baseline")
    after = await probe.fingerprint(ctx, str(workdir), [str(extra_root)])

    assert after is not None
    assert changed_nonempty_paths(before, after) == [str(artifact)]


@pytest.mark.asyncio
async def test_read_file_records_evidence_and_quantities() -> None:
    ctx = _context()
    ctx.transport.files["/app/input.txt"] = b"L=1200 mm\nF=45 kN\n"
    content, metadata = await read_file({"path": "input.txt"}, ctx)
    assert "L=1200 mm" in content
    assert metadata["sha256"]
    assert metadata["artifact"]["quantities"]
    assert {item["unit"] for item in metadata["artifact"]["quantities"]} == {"mm", "kN"}
    assert len(ctx.state.evidence) == 1


@pytest.mark.asyncio
async def test_read_file_cache_avoids_duplicate_transport_reads() -> None:
    ctx = _context()
    first_content, first_metadata = await read_file({"path": "input.txt"}, ctx)
    second_content, second_metadata = await read_file({"path": "input.txt"}, ctx)

    assert second_content == first_content
    assert second_metadata["sha256"] == first_metadata["sha256"]
    assert second_metadata["cache_hit"] is True
    read_requests = [
        request
        for request in ctx.transport.requests
        if request.get("type") == "read_file" and request.get("path") == "/app/input.txt"
    ]
    assert len(read_requests) == 1


@pytest.mark.asyncio
async def test_read_cache_invalidates_after_write() -> None:
    ctx = _context()
    await read_file({"path": "input.txt"}, ctx)
    await write_file({"path": "input.txt", "content": "updated engineering input\n"}, ctx)
    content, metadata = await read_file({"path": "input.txt"}, ctx)

    assert "updated engineering input" in content
    assert metadata.get("cache_hit") is not True


@pytest.mark.asyncio
async def test_read_cache_invalidates_after_command() -> None:
    ctx = _context()
    await read_file({"path": "input.txt"}, ctx)
    await run_command({"command": "cat /app/input.txt"}, ctx)
    _, metadata = await read_file({"path": "input.txt"}, ctx)

    assert metadata.get("cache_hit") is not True


@pytest.mark.asyncio
async def test_read_cache_invalidates_when_append_times_out_after_remote_write() -> None:
    class TimeoutAfterAppend(FakeTransport):
        failed = False

        async def request(self, payload: dict, timeout_sec: float | None = None) -> dict:
            result = await super().request(payload, timeout_sec)
            if (
                not self.failed
                and payload.get("type") == "write_file"
                and payload.get("path") == "/app/input.txt"
            ):
                self.failed = True
                raise TimeoutError
            return result

    ctx = _context()
    ctx.transport = TimeoutAfterAppend()
    await read_file({"path": "input.txt"}, ctx)
    with pytest.raises(TimeoutError):
        await write_file({"path": "input.txt", "content": "appended\n", "append": True}, ctx)
    content, metadata = await read_file({"path": "input.txt"}, ctx)

    assert "appended" in content
    assert metadata.get("cache_hit") is not True


@pytest.mark.asyncio
async def test_read_cache_invalidates_when_command_times_out_after_mutation() -> None:
    class TimeoutAfterCommand(FakeTransport):
        async def request(self, payload: dict, timeout_sec: float | None = None) -> dict:
            if payload.get("type") == "exec":
                self.files["/app/input.txt"] = b"changed by command\n"
                raise TimeoutError
            return await super().request(payload, timeout_sec)

    ctx = _context()
    ctx.transport = TimeoutAfterCommand()
    await read_file({"path": "input.txt"}, ctx)
    with pytest.raises(TimeoutError):
        await run_command({"command": "cat /app/input.txt"}, ctx)
    content, metadata = await read_file({"path": "input.txt"}, ctx)

    assert "changed by command" in content
    assert metadata.get("cache_hit") is not True


@pytest.mark.asyncio
async def test_read_cache_invalidates_when_atomic_move_times_out_after_replace() -> None:
    class TimeoutAfterMove(FakeTransport):
        failed = False

        async def request(self, payload: dict, timeout_sec: float | None = None) -> dict:
            result = await super().request(payload, timeout_sec)
            command = str(payload.get("command", ""))
            if not self.failed and payload.get("type") == "exec" and command.startswith("mv -f"):
                self.failed = True
                raise TimeoutError
            return result

    ctx = _context()
    ctx.transport = TimeoutAfterMove()
    await read_file({"path": "input.txt"}, ctx)
    with pytest.raises(TimeoutError):
        await write_file({"path": "input.txt", "content": "atomically replaced\n"}, ctx)
    content, metadata = await read_file({"path": "input.txt"}, ctx)

    assert "atomically replaced" in content
    assert metadata.get("cache_hit") is not True


@pytest.mark.asyncio
async def test_read_file_uses_unified_html_parser() -> None:
    ctx = _context()
    ctx.transport.files["/app/portal.html"] = (
        b"<html><head><title>Portal</title></head>"
        b"<body><h1>Engineering portal</h1></body></html>"
    )

    content, metadata = await read_file({"path": "portal.html"}, ctx)

    assert metadata["artifact"]["kind"] == "html"
    assert metadata["artifact"]["status"] == "complete"
    assert "html:source" in content
    assert "Engineering portal" in content

    raw_content, _ = await read_file({"path": "portal.html", "raw": True}, ctx)
    assert "<html>" in raw_content
    assert "html:source" not in raw_content


@pytest.mark.asyncio
async def test_delivery_metadata_parses_files_beyond_legacy_one_megabyte_limit() -> None:
    ctx = _context()
    content = b"x" * 1_000_001 + b"\nend-of-file"
    ctx.transport.files["/app/large.txt"] = content

    metadata = await refresh_delivery_metadata("large.txt", ctx)

    assert metadata["artifact"]["status"] == "complete"
    assert metadata["artifact"]["chunk_count"] > 0
    assert not any(
        "fingerprint only" in warning
        for warning in metadata["artifact"]["warnings"]
    )


@pytest.mark.asyncio
async def test_write_empty_file_and_append() -> None:
    ctx = _context()
    await write_file({"path": "empty.txt", "content": ""}, ctx)
    await write_file({"path": "empty.txt", "content": "abc", "append": True}, ctx)
    assert ctx.transport.files["/app/empty.txt"] == b"abc"


@pytest.mark.asyncio
async def test_append_preserves_existing_content() -> None:
    ctx = _context()
    ctx.transport.files["/app/existing.txt"] = b"original\n"
    _, metadata = await write_file(
        {"path": "existing.txt", "content": "appended\n", "append": True}, ctx
    )
    content = ctx.transport.files["/app/existing.txt"]
    assert content == b"original\nappended\n"
    assert metadata["size"] == len(content)
    assert metadata["sha256"] == hashlib.sha256(content).hexdigest()


@pytest.mark.asyncio
async def test_write_file_returns_unit_metadata() -> None:
    ctx = _context()
    _, metadata = await write_file({"path": "report.md", "content": "计算结果：F=45 kN"}, ctx)
    assert metadata["artifact"]["quantities"][0]["unit"] == "kN"
    assert ctx.state.deliveries["/app/report.md"].metadata["artifact"]["quantities"]


@pytest.mark.asyncio
async def test_run_command_policy_blocks_background_process() -> None:
    ctx = _context()
    with pytest.raises(ValueError):
        await run_command({"command": "sleep 10 &"}, ctx)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exec_result",
    [
        {"ok": False, "exit_code": 2, "output": "syntax error", "timed_out": False},
        {"ok": False, "exit_code": None, "output": "partial", "timed_out": True},
    ],
)
async def test_run_command_failure_is_not_reported_as_tool_success(exec_result: dict) -> None:
    ctx = _context()
    ctx.transport = FailureExecTransport(exec_result)
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)

    result = await executor.execute(
        ToolCall(id="failed-command", name="run_command", arguments={"command": "false"}),
        ctx,
    )

    assert result.ok is False
    assert result.metadata["exit_code"] == exec_result["exit_code"]
    assert result.metadata["timed_out"] is exec_result["timed_out"]
    assert "command exit_code=" in result.content
    assert exec_result["output"] in result.content


@pytest.mark.asyncio
async def test_state_schema_accepts_all_lesson_fields() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)

    result = await executor.execute(
        ToolCall(
            id="lesson",
            name="update_task_state",
            arguments={
                "operations": [
                    {
                        "op": "add_lesson",
                        "trigger": "Parser rejected the draft",
                        "failure": "Schema mismatch",
                        "root_cause": "Missing required field",
                        "fix": "Validate before writing",
                        "validation": "Parser exits zero",
                        "scope": "current_task",
                        "confidence": "explicit",
                    }
                ]
            },
        ),
        ctx,
    )

    assert result.ok is True
    assert ctx.state.lessons[0].scope == "current_task"
    assert ctx.state.lessons[0].failure == "Schema mismatch"
    assert ctx.state.lessons[0].root_cause == "Missing required field"


@pytest.mark.asyncio
async def test_tool_executor_returns_typed_errors() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    unknown = await executor.execute(ToolCall(id="1", name="missing", arguments={}), ctx)
    assert not unknown.ok
    invalid = await executor.execute(
        ToolCall(id="2", name="read_file", arguments={"path": 123}), ctx
    )
    assert not invalid.ok
    assert "INVALID_TOOL_ARGUMENTS" in invalid.content


@pytest.mark.asyncio
async def test_tool_executor_normalizes_strict_optional_nulls() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(
            id="strict-read",
            name="read_file",
            arguments={
                "path": "input.txt",
                "max_bytes": None,
                "offset_line": None,
                "max_lines": None,
                "pages": None,
                "sheet": None,
                "raw": None,
            },
        ),
        ctx,
    )

    assert result.ok is True
    assert "engineering input" in result.content
    assert set(result.metadata["optional_nulls_omitted"]) == {
        "max_bytes",
        "offset_line",
        "max_lines",
        "pages",
        "sheet",
        "raw",
    }


@pytest.mark.asyncio
async def test_tool_executor_rejects_required_null_after_normalization() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(id="required-null", name="read_file", arguments={"path": None, "sheet": None}),
        ctx,
    )

    assert result.ok is False
    assert result.metadata["schema_path"] == "path"
    assert result.metadata["received"] is None


def test_strict_and_canonical_read_schemas_share_optional_semantics() -> None:
    strict_schema = strictify_tool_schema(READ_SCHEMA)
    assert strict_schema is not None
    arguments = {
        "path": "input.txt",
        "max_bytes": None,
        "offset_line": None,
        "max_lines": None,
        "pages": None,
        "sheet": None,
        "raw": None,
    }
    validate_structured(arguments, strict_schema)

    normalized, omitted = normalize_optional_nulls(arguments, READ_SCHEMA)

    assert normalized == {"path": "input.txt"}
    assert set(omitted) == {
        "max_bytes",
        "offset_line",
        "max_lines",
        "pages",
        "sheet",
        "raw",
    }
    validate_structured(normalized, READ_SCHEMA)


def test_state_schema_uses_flat_operations() -> None:
    assert strictify_tool_schema(STATE_SCHEMA) is None
    assert set(STATE_SCHEMA["properties"]) == {"operations"}
    operations = STATE_SCHEMA["properties"]["operations"]
    assert operations["maxItems"] == 8
    item = operations["items"]
    assert "oneOf" not in item
    assert item["required"] == ["op"]
    assert item["additionalProperties"] is False
    calculation_rule = next(
        rule
        for rule in item["allOf"]
        if rule["if"]["properties"]["op"]["const"] == "add_calculation"
    )
    assert calculation_rule["then"]["required"] == [
        "formula",
        "value",
        "unit",
        "dimension",
    ]
    assert "add_calculation requires formula, value, unit, dimension" in operations["description"]
    assert set(item["properties"]["op"]["enum"]) == {
        "set_goal",
        "set_contract",
        "upsert_requirement",
        "set_requirement_status",
        "upsert_plan",
        "add_constraint",
        "add_evidence",
        "add_standard",
        "add_calculation",
        "add_decision",
        "add_open_question",
        "add_lesson",
        "register_delivery",
    }
    assert {"op", "statement", "source", "acceptance", "hard"} <= set(
        item["properties"]
    )
    assert {
        "revision",
        "supersedes",
        "acceptance_test",
        "hard_constraint",
        "confidence",
        "kind",
        "edition",
        "applicability",
        "source_refs",
        "symbol",
        "failure",
        "root_cause",
        "scope",
    } <= set(item["properties"])
    validate_structured(
        {
            "operations": [
                {
                    "op": "add_lesson",
                    "fix": "Validate before writing",
                    "scope": "current_task",
                }
            ]
        },
        STATE_SCHEMA,
    )


def test_optional_null_normalization_recurses_into_nested_objects() -> None:
    schema = {
        "type": "object",
        "properties": {
            "options": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
                "required": ["name"],
            }
        },
        "required": ["options"],
    }

    normalized, omitted = normalize_optional_nulls(
        {"options": {"name": "demo", "enabled": None}}, schema
    )

    assert normalized == {"options": {"name": "demo"}}
    assert omitted == ["options.enabled"]
    validate_structured(normalized, schema)


@pytest.mark.asyncio
async def test_truncated_read_marks_prefix_fingerprint() -> None:
    ctx = _context()
    ctx.transport = TruncatedTransport()
    _, metadata = await read_file({"path": "input.txt"}, ctx)
    assert metadata["artifact"]["status"] == "partial"
    assert metadata["artifact"]["metadata"]["truncated"] is True
    assert metadata["artifact"]["metadata"]["sha256_scope"] == "prefix"


@pytest.mark.asyncio
async def test_tool_budget_is_shared() -> None:
    ctx = _context()
    ctx.tool_budget = ToolBudget(1)
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    await executor.execute(ToolCall(id="1", name="read_file", arguments={"path": "input.txt"}), ctx)
    with pytest.raises(BudgetExceeded):
        await executor.execute(
            ToolCall(id="2", name="read_file", arguments={"path": "input.txt"}), ctx
        )


@pytest.mark.asyncio
async def test_large_write_spans_chunks_without_overwriting() -> None:
    ctx = _context()
    content = "a" * (8 * 1024 * 1024) + "tail"
    await write_file({"path": "big.txt", "content": content}, ctx)
    assert ctx.transport.files["/app/big.txt"] == content.encode("utf-8")


@pytest.mark.asyncio
async def test_run_command_blocks_path_escape_outside_roots() -> None:
    ctx = _context()
    with pytest.raises(ValueError):
        await run_command({"command": "cat /etc/passwd"}, ctx)
    with pytest.raises(ValueError):
        await run_command({"command": "cat ../secret.txt"}, ctx)


@pytest.mark.asyncio
async def test_run_command_allows_workdir_paths() -> None:
    ctx = _context()
    content, _metadata = await run_command({"command": "cat /app/input.txt"}, ctx)
    assert content == "ok\n"  # FakeTransport 对未知 exec 返回 ok


@pytest.mark.asyncio
async def test_read_file_preserves_complete_medium_source_excerpt_and_invalidates_on_write() -> (
    None
):
    ctx = _context()
    medium_json = "\n".join(f'{{"row": {idx}, "value": "site-spec"}}' for idx in range(250))
    ctx.transport.files["/app/agent_view.json"] = medium_json.encode("utf-8")

    await read_file({"path": "agent_view.json"}, ctx)
    summary = json.loads(ctx.state.prompt_summary())
    note = next(
        item for item in summary["source_notes"] if item["source"] == "/app/agent_view.json"
    )
    assert note["excerpt_complete"] is True
    assert "L250:" in note["excerpt"]

    # Paged follow-up inspection of an unchanged file must not clobber the full cache.
    await read_file({"path": "agent_view.json", "offset_line": 200, "max_lines": 20}, ctx)
    summary_after_page = json.loads(ctx.state.prompt_summary())
    note_after_page = next(
        item
        for item in summary_after_page["source_notes"]
        if item["source"] == "/app/agent_view.json"
    )
    assert note_after_page["excerpt_complete"] is True
    assert "L1:" in note_after_page["excerpt"] and "L250:" in note_after_page["excerpt"]

    # Modifying the file invalidates stale cached excerpts.
    await write_file({"path": "agent_view.json", "content": '{"updated": true}\n'}, ctx)
    summary_after_write = json.loads(ctx.state.prompt_summary())
    assert all(
        item["source"] != "/app/agent_view.json" for item in summary_after_write["source_notes"]
    )


@pytest.mark.asyncio
async def test_read_file_marks_complete_when_requested_lines_exceed_total() -> None:
    ctx = _context()
    text = "\n".join(f'{{"row": {index}}}' for index in range(201))
    ctx.transport.files["/app/agent_view.json"] = text.encode("utf-8")

    content, metadata = await read_file(
        {"path": "agent_view.json", "max_lines": 600}, ctx
    )

    assert "L201:" in content
    assert metadata["excerpt_complete"] is True
    assert metadata["total_lines"] == 201
    assert metadata["returned_through_line"] == 201
    note = json.loads(ctx.state.prompt_summary())["source_notes"][0]
    assert note["excerpt_complete"] is True
    assert "L201:" in note["excerpt"]


@pytest.mark.asyncio
async def test_source_notes_keep_full_large_excerpt_without_preview_budget() -> None:
    ctx = _context()
    text = "\n".join(f"L{index}:" + "x" * 40 for index in range(1, 3001))
    ctx.transport.files["/app/large.txt"] = text.encode("utf-8")

    await read_file({"path": "large.txt"}, ctx)
    summary = json.loads(ctx.state.prompt_summary())
    note = next(item for item in summary["source_notes"] if item["source"] == "/app/large.txt")

    assert note["excerpt_complete"] is True
    assert note["preview_only"] is False
    assert len(note["excerpt"]) > 100_000
    assert "L3000:" in note["excerpt"]


@pytest.mark.asyncio
async def test_state_receipt_source_index_has_descriptors_not_preview_content() -> None:
    ctx = _context()
    ctx.transport.files["/app/input.txt"] = b"first\nsecond\n"
    await read_file({"path": "input.txt", "max_lines": 1}, ctx)

    _content, metadata = await update_task_state(
        {"operations": [{"op": "set_goal", "goal": "descriptor receipt"}]}, ctx
    )

    index = metadata["current_state"]["source_note_index"]
    assert index[0]["excerpt_complete"] is False
    assert index[0]["returned_through_line"] == 1
    assert "excerpt" not in index[0]
    assert metadata["current_state"]["contract"]["goal"] == "descriptor receipt"


@pytest.mark.asyncio
async def test_tool_schema_error_returns_structured_metadata() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(id="bad-state", name="update_task_state", arguments={"bogus": True}),
        ctx,
    )

    assert result.ok is False
    assert "INVALID_TOOL_ARGUMENTS" in result.content
    assert result.metadata["error_category"] == "SCHEMA_VALIDATION"
    assert result.metadata["schema_path"] == "<root>"
    assert result.metadata["retryable"] is True


@pytest.mark.asyncio
async def test_update_task_state_uses_small_canonical_patch() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(
            id="canonical-state",
            name="update_task_state",
            arguments={
                "operations": [
                    {"op": "set_goal", "goal": "Produce a verified engineering report"},
                    {"op": "add_constraint", "text": "Keep outside wetland buffer"},
                    {
                        "op": "upsert_requirement",
                        "statement": "Submit engineering report",
                        "source": "task_instruction",
                        "acceptance": "Report exists and parses",
                        "hard": True,
                    },
                    {"op": "set_contract", "deliverables": ["/app/report.md"]},
                    {"op": "register_delivery", "path": "/app/report.md"},
                    {"op": "add_open_question", "text": "Confirm survey datum"},
                ]
            },
        ),
        ctx,
    )
    assert result.ok is True
    assert ctx.state.contract.goal == "Produce a verified engineering report"
    assert any(
        item.text == "Keep outside wetland buffer"
        for item in ctx.state.constraints.values()
    )
    requirement = next(iter(ctx.state.requirements.values()))
    assert requirement.statement == "Submit engineering report"
    assert requirement.acceptance_test == "Report exists and parses"
    assert requirement.hard_constraint is True
    assert "/app/report.md" in ctx.state.contract.deliverables
    assert "/app/report.md" in ctx.state.deliveries
    assert ctx.state.open_questions == ["Confirm survey datum"]
    assert result.metadata["payload_chars"] > 0


def test_state_schema_rejects_calculation_without_value() -> None:
    calculation = {
        "op": "add_calculation",
        "formula": "0.151 * 89600",
        "unit": "m2",
        "dimension": [2, 0, 0, 0, 0, 0, 0],
    }
    with pytest.raises(StructuredOutputError, match="value"):
        validate_structured({"operations": [calculation]}, STATE_SCHEMA)

    validate_structured(
        {"operations": [{**calculation, "value": 13529.6}]},
        STATE_SCHEMA,
    )


@pytest.mark.asyncio
async def test_flat_state_operation_validates_required_fields() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(
            id="missing-summary",
            name="update_task_state",
            arguments={"operations": [{"op": "add_evidence", "source": "file.md"}]},
        ),
        ctx,
    )
    assert result.ok is False
    assert result.metadata["error_category"] == "SCHEMA_VALIDATION"
    assert result.metadata["schema_path"] == "operations.0"


@pytest.mark.asyncio
async def test_unknown_state_operation_tool_gets_correction_hint() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(
            id="wrong-tool",
            name="add_lesson",
            arguments={"trigger": "x", "fix": "y"},
        ),
        ctx,
    )
    assert result.ok is False
    assert "update_task_state" in result.content
    assert '"op":"add_lesson"' in result.content


@pytest.mark.asyncio
async def test_update_task_state_rejects_oversized_payload() -> None:
    ctx = _context()
    ctx.settings = Settings(max_state_payload_chars=20)
    executor = ToolExecutor(build_registry(), ctx.settings, ctx.observer)
    result = await executor.execute(
        ToolCall(
            id="large-state",
            name="update_task_state",
            arguments={
                "update": {"operations": [{"op": "add_decision", "text": "x" * 100}]}
            },
        ),
        ctx,
    )
    assert result.ok is False
    assert result.metadata["error_category"] == "PAYLOAD_TOO_LARGE"
    assert "Split it into smaller updates" in result.content


@pytest.mark.asyncio
async def test_update_task_state_keeps_open_questions_separate_from_decisions() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(
            id="questions",
            name="update_task_state",
            arguments={
                "update": {
                    "operations": [
                        {
                            "op": "set_contract",
                            "deliverables": ["/app/out.ifc"],
                            "assumptions": ["Survey datum assumed NAVD88"],
                        },
                        {
                            "op": "upsert_requirement",
                            "statement": "Keep outside wetland buffer",
                        },
                        {"op": "add_open_question", "text": "Confirm governing edition"},
                    ]
                }
            },
        ),
        ctx,
    )
    assert result.ok is True
    assert "Survey datum assumed NAVD88" in ctx.state.contract.assumptions
    assert ctx.state.open_questions == ["Confirm governing edition"]
    assert "Confirm governing edition" not in ctx.state.decisions


@pytest.mark.asyncio
async def test_idempotent_replay_only_executes_one_concurrent_overwrite() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    arguments = {"path": "/app/report.txt", "content": "baseline"}

    results = await asyncio.gather(
        executor.execute(ToolCall(id="w1", name="write_file", arguments=arguments), ctx),
        executor.execute(ToolCall(id="w2", name="write_file", arguments=arguments), ctx),
    )

    assert all(result.ok for result in results)
    assert sum(bool(result.metadata.get("idempotent_replay")) for result in results) == 1
    writes = [
        request for request in ctx.transport.requests if request.get("type") == "write_file"
    ]
    assert len(writes) == 1


@pytest.mark.asyncio
async def test_append_and_intervening_mutation_invalidate_idempotency() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    append = ToolCall(
        id="a1",
        name="write_file",
        arguments={"path": "/app/report.txt", "content": "x", "append": True},
    )
    first = await executor.execute(append, ctx)
    second = await executor.execute(append.model_copy(update={"id": "a2"}), ctx)
    assert first.ok and second.ok
    assert not first.metadata.get("idempotent_replay")
    assert not second.metadata.get("idempotent_replay")
    assert ctx.transport.files["/app/report.txt"] == b"xx"

    overwrite = ToolCall(
        id="w1", name="write_file", arguments={"path": "/app/other.txt", "content": "a"}
    )
    await executor.execute(overwrite, ctx)
    await executor.execute(
        ToolCall(
            id="w2", name="write_file", arguments={"path": "/app/third.txt", "content": "b"}
        ),
        ctx,
    )
    replayed = await executor.execute(overwrite.model_copy(update={"id": "w3"}), ctx)
    assert not replayed.metadata.get("idempotent_replay")


@pytest.mark.asyncio
async def test_verifier_command_allows_checks_but_rejects_mutation() -> None:
    ctx = _context()
    allowed, metadata = await run_verifier_command(
        {"command": "python3 -c 'print(1)'"}, ctx
    )
    assert "exit_code=0" not in allowed
    assert metadata["verification_command"] is True
    assert metadata["exit_code"] == 0
    assert metadata["verification_integrity"] == "ok"

    with pytest.raises(ValueError, match="redirection"):
        await run_verifier_command({"command": "echo value > /app/report.txt"}, ctx)
    with pytest.raises(ValueError, match="Mutating command"):
        await run_verifier_command({"command": "rm /app/report.txt"}, ctx)


@pytest.mark.asyncio
async def test_verifier_command_failure_is_not_reported_as_success() -> None:
    ctx = _context()
    ctx.transport = FailureExecTransport(
        {"ok": False, "exit_code": 1, "output": "check failed", "timed_out": False}
    )

    with pytest.raises(ToolExecutionError) as excinfo:
        await run_verifier_command({"command": "python3 check.py"}, ctx)

    assert excinfo.value.metadata["exit_code"] == 1
    assert "check failed" in excinfo.value.content


@pytest.mark.asyncio
async def test_verifier_command_detects_workspace_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _context()
    snapshots = iter(
        [{"/app/report.txt": "1:1:old"}, {"/app/report.txt": "2:1:new"}]
    )

    async def fake_fingerprint(
        _ctx: Any, _workdir: str, _extra_roots: list[str]
    ) -> dict[str, str]:
        return next(snapshots)

    monkeypatch.setattr(WorkspaceEffectProbe, "fingerprint", fake_fingerprint)
    with pytest.raises(ToolExecutionError) as excinfo:
        await run_verifier_command({"command": "python3 -c 'print(1)'"}, ctx)

    assert excinfo.value.metadata["verification_integrity"] == "failed"
    assert excinfo.value.metadata["changed_paths"] == ["/app/report.txt"]


@pytest.mark.asyncio
async def test_set_requirement_status_updates_constraint_ledger() -> None:
    ctx = _context()
    requirement = ctx.state.add_requirement(
        "Output", "Output must exist", "/app/task.md", item_id="R1"
    )
    evidence = ctx.state.add_evidence("file", "/app/output.txt", "Output exists")
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(
            id="status",
            name="update_task_state",
            arguments={
                "update": {
                    "operations": [
                        {
                            "op": "set_requirement_status",
                            "id": requirement.id,
                            "status": "satisfied",
                            "evidence_ids": [evidence.id],
                            "note": "checked",
                        }
                    ]
                }
            },
        ),
        ctx,
    )
    assert result.ok is True
    assert requirement.verification_status == "satisfied"
    assert ctx.state.constraints["c1"].requirement_id == "R1"
