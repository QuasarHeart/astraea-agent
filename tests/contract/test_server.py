"""服务连接生命周期测试。"""

from __future__ import annotations

import json

import pytest

from astraea_agent.config import Settings
from astraea_agent.server import handle_connection
from tests.fakes import FakeWebSocket


@pytest.mark.asyncio
async def test_server_sends_done_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeRunner:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def run(self) -> str:
            return "交付完成"

    monkeypatch.setattr("astraea_agent.server.AgentRunner", FakeRunner)
    ws = FakeWebSocket()
    await ws.incoming.put(
        json.dumps(
            {
                "type": "task",
                "protocol": 1,
                "session": "s",
                "instruction": "完成任务",
                "workdir": "/app",
                "limits": {"agent_timeout_sec": 60},
                "mcp_servers": [],
            }
        )
    )

    await handle_connection(ws, Settings())

    assert ws.sent[-1] == {"type": "done", "final_message": "交付完成"}
    assert ws.closed
