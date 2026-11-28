"""PLE WebSocket service entry point."""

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
    observer = Observer(
        audit_enabled=settings.audit_enabled,
    )
    transport: PLETransport | None = None
    runner: AgentRunner | None = None
    observer.audit_event(
        "audit.started",
        enabled=settings.audit_enabled,
        path=str(observer.audit.path),
        raw_stream=settings.audit_raw_stream,
    )
    try:
        raw = await websocket.recv()
        envelope = parse_task_message(raw)
        observer.audit_event("task.received", envelope=envelope.model_dump())
        transport = PLETransport(websocket, observer, settings.max_inflight_requests)
        runner = AgentRunner(envelope, transport, settings, observer)
        summary = await runner.run()
        await transport.done(summary)
    except Exception as exc:
        logger.exception("PLE task terminated abnormally")
        if transport is not None:
            try:
                await transport.error(f"Astraea Agent host error: {type(exc).__name__}")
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
        observer.close()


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
        logger.info("Astraea Agent listening on 0.0.0.0:%s", port)
        await asyncio.Future()


def main() -> None:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    asyncio.run(serve())
