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
