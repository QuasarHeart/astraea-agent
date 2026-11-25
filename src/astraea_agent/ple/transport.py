"""PLE WebSocket bidirectional transport and request correlation."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any

from ..observability import Observer

MAX_FRAME_BYTES = 16 * 1024 * 1024


class TransportClosed(RuntimeError):
    """WebSocket closed."""


class TaskCancelled(Exception):
    """Task cancelled by the evaluator."""


class ToolTimeout(TimeoutError):
    """Tool request timed out."""


class PLETransport:
    """Single-connection transport client; all sends go through one write lock."""

    def __init__(self, websocket: Any, observer: Observer, max_inflight: int = 4) -> None:
        self._ws = websocket
        self._observer = observer
        self._writer_lock = asyncio.Lock()
        self._inflight = asyncio.Semaphore(max_inflight)
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._closed = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.cancel_reason: str | None = None
        self._reader_task = asyncio.create_task(self._read_loop(), name="ple-reader")

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._closed.is_set():
            raise TransportClosed("WebSocket closed")
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > MAX_FRAME_BYTES:
            raise ValueError("Outbound frame exceeds 16 MiB")
        async with self._writer_lock:
            await self._ws.send(raw)

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    message = json.loads(raw)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._observer.emit("ple.protocol_error", reason="invalid_json")
                    continue
                if not isinstance(message, dict):
                    self._observer.emit("ple.protocol_error", reason="not_object")
                    continue
                kind = message.get("type")
                if kind == "result":
                    request_id = message.get("id")
                    if not isinstance(request_id, str):
                        continue
                    future = self._pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result(message)
                elif kind == "cancel":
                    self._observer.audit_event("ple.cancel", message=message)
                    self.cancel_reason = str(message.get("reason", "cancelled"))
                    self.cancelled.set()
                    self._observer.emit("ple.cancel", reason=self.cancel_reason)
                    for future in tuple(self._pending.values()):
                        if not future.done():
                            future.set_exception(TaskCancelled(self.cancel_reason))
                else:
                    self._observer.emit("ple.protocol_error", reason="unknown_message", kind=kind)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._observer.emit("ple.connection_error", error=type(exc).__name__)
        finally:
            self._closed.set()
            for future in tuple(self._pending.values()):
                if not future.done():
                    future.set_exception(TransportClosed("WebSocket closed"))

    async def request(
        self,
        payload: dict[str, Any],
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        if self.cancelled.is_set():
            raise TaskCancelled(self.cancel_reason or "cancelled")
        request_id = uuid.uuid4().hex
        self._observer.audit_event("ple.request", request_id=request_id, payload=payload)
        future = asyncio.get_running_loop().create_future()
        async with self._inflight:
            self._pending[request_id] = future
            try:
                await self._send({**payload, "id": request_id})
                if timeout_sec is None:
                    result = await future
                else:
                    result = await asyncio.wait_for(future, timeout=timeout_sec)
                self._observer.audit_event(
                    "ple.result",
                    request_id=request_id,
                    payload_type=payload.get("type"),
                    result=result,
                )
                return result
            except TimeoutError as exc:
                self._observer.audit_event(
                    "ple.timeout", request_id=request_id, payload_type=payload.get("type")
                )
                raise ToolTimeout(f"Request timed out: {payload.get('type')}") from exc
            finally:
                self._pending.pop(request_id, None)

    async def log(self, text: str) -> None:
        payload = {"type": "log", "text": text[:4096]}
        self._observer.audit_event("ple.message", payload=payload)
        await self._send(payload)

    async def usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cache_read_tokens: int = 0,
    ) -> None:
        payload = {
            "type": "usage",
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cache_read_tokens": cache_read_tokens,
        }
        self._observer.audit_event("ple.message", payload=payload)
        await self._send(payload)

    async def done(self, final_message: str) -> None:
        payload = {"type": "done", "final_message": final_message}
        self._observer.audit_event("ple.message", payload=payload)
        await self._send(payload)

    async def error(self, message: str) -> None:
        payload = {"type": "error", "message": message[:4096]}
        self._observer.audit_event("ple.message", payload=payload)
        await self._send(payload)

    async def close(self) -> None:
        self._closed.set()
        self._reader_task.cancel()
        await asyncio.gather(self._reader_task, return_exceptions=True)
        await self._ws.close()
