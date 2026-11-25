"""Full audit log for local debugging (bounded, image-redacted)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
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


class AuditLogger:
    """Write temp JSONL and mirror to stdout for serve.log capture."""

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
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.touch(exist_ok=True)

    def event(self, name: str, **data: Any) -> None:
        if not self.enabled:
            return
        try:
            with self._lock:
                if self.path.exists() and self.path.stat().st_size > _MAX_AUDIT_BYTES:
                    return
                self._sequence += 1
                payload = redact(jsonable(data))
                # Keep per-event lines bounded; large histories are already
                # visible incrementally across turns.
                if name == "model.request" and "request" in payload:
                    request: Any = payload["request"]
                    if isinstance(request, dict) and isinstance(request.get("messages"), list):
                        # Summarize incremental growth instead of re-dumping prefix.
                        messages = request["messages"]
                        request["messages"] = [
                            {
                                **m,
                                "content": (
                                    str(m.get("content"))[:800]
                                    if isinstance(m.get("content"), str)
                                    and len(str(m.get("content", ""))) > 800
                                    else m.get("content")
                                ),
                            }
                            if isinstance(m, dict)
                            else m
                            for m in messages
                        ]
                        request["messages_total"] = len(messages)
                        payload["request"] = request
                record = {
                    "seq": self._sequence,
                    "ts": time.time(),
                    "run_id": self.run_id,
                    "event": name,
                    "data": payload,
                }
                line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                if len(line.encode("utf-8")) > 2 * 1024 * 1024:
                    line = line[: 2 * 1024 * 1024] + " ...[audit line truncated]"
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                logger.info("ASTRAEA_AUDIT=%s", line)
        except Exception:
            logger.exception("Full audit write failed: %s", name)
