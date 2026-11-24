"""PLE 传输关联、乱序结果与取消测试。"""

from __future__ import annotations

import asyncio
import json

import pytest

from astraea_agent.observability import Observer
from astraea_agent.ple import PLETransport, TaskCancelled
from tests.fakes import FakeWebSocket


async def _wait_sent(ws: FakeWebSocket, count: int) -> None:
    for _ in range(100):
        if len(ws.sent) >= count:
            return
        await asyncio.sleep(0)
    raise AssertionError("请求未及时发送")


@pytest.mark.asyncio
async def test_out_of_order_results_are_correlated() -> None:
    ws = FakeWebSocket()
    transport = PLETransport(ws, Observer())
    first = asyncio.create_task(transport.request({"type": "exec", "command": "pwd"}))
    second = asyncio.create_task(transport.request({"type": "read_file", "path": "/app/a"}))
    await _wait_sent(ws, 2)
    first_id = ws.sent[0]["id"]
    second_id = ws.sent[1]["id"]

    await ws.incoming.put(json.dumps({"type": "result", "id": second_id, "output": "second"}))
    await ws.incoming.put(json.dumps({"type": "result", "id": first_id, "output": "first"}))

    assert (await first)["output"] == "first"
    assert (await second)["output"] == "second"
    await transport.close()


@pytest.mark.asyncio
async def test_cancel_interrupts_pending_request() -> None:
    ws = FakeWebSocket()
    transport = PLETransport(ws, Observer())
    pending = asyncio.create_task(transport.request({"type": "exec", "command": "sleep 10"}))
    await _wait_sent(ws, 1)
    await ws.incoming.put(json.dumps({"type": "cancel", "reason": "timeout"}))

    with pytest.raises(TaskCancelled):
        await pending
    assert transport.cancelled.is_set()
    await transport.close()


@pytest.mark.asyncio
async def test_malformed_frame_does_not_kill_reader() -> None:
    ws = FakeWebSocket()
    observer = Observer()
    transport = PLETransport(ws, observer)
    await ws.incoming.put("not-json")
    await asyncio.sleep(0)
    assert any(event.name == "ple.protocol_error" for event in observer.events())
    await transport.close()
