"""工作区工具与执行管道测试。"""

from __future__ import annotations

import hashlib

import pytest

from astraea_agent.config import Settings
from astraea_agent.contracts import ToolCall
from astraea_agent.mcp import MCPClient
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget, BudgetExceeded
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolBudget, ToolContext, ToolExecutor
from astraea_agent.tools.catalog import build_registry
from astraea_agent.tools.workspace import read_file, run_command, write_file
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
async def test_tool_executor_returns_typed_errors() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    unknown = await executor.execute(ToolCall(id="1", name="missing", arguments={}), ctx)
    assert not unknown.ok
    invalid = await executor.execute(
        ToolCall(id="2", name="read_file", arguments={"path": 123}), ctx
    )
    assert not invalid.ok
    assert "Invalid tool arguments" in invalid.content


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
    import json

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
async def test_update_task_state_accepts_assumptions_notes_without_schema_rejection() -> None:
    ctx = _context()
    executor = ToolExecutor(build_registry(), Settings(), ctx.observer)
    result = await executor.execute(
        ToolCall(
            id="u1",
            name="update_task_state",
            arguments={
                "update": {
                    "contract": {"deliverables": ["/app/out.ifc"]},
                    "requirements": [{"text": "Keep outside wetland buffer"}],
                    "assumptions_notes": ["Survey datum assumed NAVD88"],
                }
            },
        ),
        ctx,
    )
    assert result.ok is True
    assert "Survey datum assumed NAVD88" in ctx.state.contract.assumptions
    assert "Survey datum assumed NAVD88" in ctx.state.decisions


@pytest.mark.asyncio
async def test_identical_reread_gets_duplicate_notice_until_written() -> None:
    ctx = _context()
    ctx.transport.files["/app/input.txt"] = b"hello\nworld\n"

    first, meta1 = await read_file({"path": "input.txt"}, ctx)
    assert not first.startswith("[DUPLICATE READ DETECTED]")
    assert meta1["read_count"] == 1

    second, meta2 = await read_file({"path": "input.txt"}, ctx)
    assert second.startswith("[DUPLICATE READ DETECTED]")
    assert "source_notes" in second
    assert meta2["read_count"] == 2

    # A paged read requests different content and must not be flagged.
    paged, meta3 = await read_file({"path": "input.txt", "offset_line": 2, "max_lines": 1}, ctx)
    assert not paged.startswith("[DUPLICATE READ DETECTED]")
    assert meta3["read_count"] == 1

    # After a write, the next full read is legitimate again.
    await write_file({"path": "input.txt", "content": "hello\nchanged\n"}, ctx)
    third, meta4 = await read_file({"path": "input.txt"}, ctx)
    assert not third.startswith("[DUPLICATE READ DETECTED]")
    assert meta4["read_count"] == 1
