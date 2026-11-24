"""PLE WebSocket 服务入口。"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

import websockets

from .agent import AgentRunner
from .config import Settings, load_settings
from .observability import Observer
from .ple import PLETransport, parse_task_message

logger = logging.getLogger(__name__)


async def handle_connection(websocket: Any, settings: Settings) -> None:
    observer = Observer()
    transport: PLETransport | None = None
    runner: AgentRunner | None = None
    try:
        raw = await websocket.recv()
        envelope = parse_task_message(raw)
        transport = PLETransport(websocket, observer, settings.max_inflight_requests)
        runner = AgentRunner(envelope, transport, settings, observer)
        summary = await runner.run()
        await transport.done(summary)
    except Exception as exc:
        logger.exception("PLE 任务异常终止")
        if transport is not None:
            try:
                await transport.error(f"Astraea Agent 宿主错误: {type(exc).__name__}")
            except Exception:
                pass
    finally:
        if runner is not None:
            gateway = getattr(runner, "gateway", None)
            if gateway is not None:
                await gateway.close()
        if transport is not None:
            await transport.close()
        else:
            await websocket.close()


async def serve(settings: Settings | None = None) -> None:
    settings = settings or load_settings()
    port = int(os.environ.get("PORT", "8000"))
    async with websockets.serve(
        lambda ws: handle_connection(ws, settings),
        "0.0.0.0",
        port,
        max_size=16 * 1024 * 1024,
        ping_interval=None,
    ):
        logger.info("Astraea Agent 正在监听 0.0.0.0:%s", port)
        await asyncio.Future()


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(serve())
