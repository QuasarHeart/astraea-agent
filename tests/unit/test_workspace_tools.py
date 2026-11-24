"""工作区工具与执行管道测试。"""

from __future__ import annotations

import pytest

from astraea_agent.config import Settings
from astraea_agent.contracts import ToolCall
from astraea_agent.mcp import MCPClient
from astraea_agent.observability import Observer
from astraea_agent.runtime import Budget
from astraea_agent.security import RemotePathPolicy
from astraea_agent.state import TaskContract, TaskState
from astraea_agent.tools import ToolContext, ToolExecutor
from astraea_agent.tools.catalog import build_registry
from astraea_agent.tools.workspace import read_file, run_command, write_file
from tests.fakes import FakeTransport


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
    await write_file({"path": "existing.txt", "content": "appended\n", "append": True}, ctx)
    assert ctx.transport.files["/app/existing.txt"] == b"original\nappended\n"


@pytest.mark.asyncio
async def test_write_file_returns_unit_metadata() -> None:
    ctx = _context()
    _, metadata = await write_file(
        {"path": "report.md", "content": "计算结果：F=45 kN"}, ctx
    )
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
    assert "参数不合法" in invalid.content
