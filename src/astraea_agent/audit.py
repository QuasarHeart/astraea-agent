"""Full audit log for local debugging (bounded, image-redacted)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import queue
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "password",
    "secret",
    "access_token",
    "refresh_token",
    "client_secret",
    "mcp-session-id",
}
_SECRET_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),
)

_MAX_AUDIT_BYTES = 200 * 1024 * 1024
_IMAGE_RE = re.compile(r"data:image/[a-zA-Z0-9.+-]+;base64,[A-Za-z0-9+/=]+")
_AUDIT_TAIL_MESSAGES = 8
_AUDIT_TEXT_PREVIEW = 800
_AUDIT_LARGE_TEXT = 4000


def _redact_text(value: str) -> str:
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("[REDACTED]", value)

    def _image_stub(match: re.Match[str]) -> str:
        raw = match.group(0)
        # Never log megabytes of pixels; keep a fingerprint stub instead.
        digest = hashlib.sha256(raw.encode("ascii", errors="ignore")).hexdigest()[:12]
        return f"<image_b64 sha256={digest} bytes={len(raw)}>"

    return _IMAGE_RE.sub(_image_stub, value)


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in _SENSITIVE_KEYS or lowered.endswith("_api_key"):
                cleaned[str(key)] = "[REDACTED]"
            elif lowered == "image_b64" and isinstance(item, str) and len(item) > 200:
                digest = hashlib.sha256(item.encode("ascii", errors="ignore")).hexdigest()[:12]
                cleaned[str(key)] = f"<image_b64 sha256={digest} bytes={len(item)}>"
            else:
                cleaned[str(key)] = redact(item)
        return cleaned
    if isinstance(value, list):
        return [redact(item) for item in value]
    if isinstance(value, tuple):
        return [redact(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _archived_text(value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return (
        f"<archived {len(value)} chars sha256={digest} "
        f"preview={value[:_AUDIT_TEXT_PREVIEW]}>"
    )


def _compact_audit_payload(value: Any, key: str = "") -> Any:
    if isinstance(value, dict):
        return {str(name): _compact_audit_payload(item, str(name)) for name, item in value.items()}
    if isinstance(value, list):
        return [_compact_audit_payload(item, key) for item in value]
    if (
        isinstance(value, str)
        and key in {"content", "raw_content", "output", "arguments"}
        and len(value) > _AUDIT_LARGE_TEXT
    ):
        return _archived_text(value)
    return value


class AuditLogger:
    """Bounded async JSONL writer with incremental request summaries."""

    def __init__(
        self,
        run_id: str,
        enabled: bool = False,
        path: Path | None = None,
    ) -> None:
        self.run_id = run_id
        self.enabled = enabled
        audit_dir = os.environ.get("ASTRAEA_AUDIT_DIR")
        self.path = (
            path or Path(audit_dir) / f"{run_id}.jsonl"
            if audit_dir
            else path or Path(tempfile.gettempdir()) / "astraea-audit" / f"{run_id}.jsonl"
        )
        self._sequence = 0
        self._lock = threading.Lock()
        self._closed = False
        self._dropped = 0
        self._queue: queue.Queue[Any] | None = None
        self._writer: threading.Thread | None = None
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.touch(exist_ok=True)
            self._queue = queue.Queue(maxsize=4096)
            self._writer = threading.Thread(
                target=self._writer_loop,
                name=f"audit-{run_id}",
                daemon=True,
            )
            self._writer.start()

    def _prepare_payload(self, name: str, data: dict[str, Any]) -> dict[str, Any]:
        payload = redact(jsonable(data))
        if name == "model.request" and isinstance(payload.get("request"), dict):
            request = payload["request"]
            messages = request.get("messages")
            if isinstance(messages, list):
                serialized = json.dumps(messages, ensure_ascii=False, sort_keys=True)
                request["messages_sha256"] = hashlib.sha256(
                    serialized.encode("utf-8")
                ).hexdigest()[:16]
                request["messages_total"] = len(messages)
                request["messages_omitted"] = max(0, len(messages) - _AUDIT_TAIL_MESSAGES)
                request["messages"] = messages[-_AUDIT_TAIL_MESSAGES:]
        return _compact_audit_payload(payload)

    def _writer_loop(self) -> None:
        assert self._queue is not None
        while True:
            item = self._queue.get()
            try:
                if item is None:
                    return
                if isinstance(item, tuple) and item[0] == "barrier":
                    item[1].set()
                    continue
                self._write_record(item)
            except Exception:
                logger.exception("Full audit write failed")
            finally:
                self._queue.task_done()

    def _write_record(self, record: dict[str, Any]) -> None:
        if self.path.exists() and self.path.stat().st_size > _MAX_AUDIT_BYTES:
            return
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        if len(line.encode("utf-8")) > 2 * 1024 * 1024:
            line = line[: 2 * 1024 * 1024] + " ...[audit line truncated]"
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
        logger.info("ASTRAEA_AUDIT=%s", line)

    def event(self, name: str, **data: Any) -> None:
        if not self.enabled or self._closed or self._queue is None:
            return
        try:
            payload = self._prepare_payload(name, data)
            with self._lock:
                self._sequence += 1
                record = {
                    "seq": self._sequence,
                    "ts": time.time(),
                    "run_id": self.run_id,
                    "event": name,
                    "data": payload,
                }
            self._queue.put_nowait(record)
        except queue.Full:
            self._dropped += 1
            logger.warning("Audit queue full; dropped event %s", name)
        except Exception:
            logger.exception("Full audit event preparation failed: %s", name)

    def flush(self, timeout: float = 5.0) -> None:
        if self._queue is None or self._closed:
            return
        barrier = threading.Event()
        try:
            self._queue.put(("barrier", barrier), timeout=timeout)
            barrier.wait(timeout)
        except queue.Full:
            logger.warning("Audit flush timed out because the queue is full")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._queue is not None:
            try:
                self._queue.put(None, timeout=1.0)
            except queue.Full:
                logger.warning("Audit close timed out because the queue is full")
        if self._writer is not None:
            self._writer.join(timeout=5.0)
