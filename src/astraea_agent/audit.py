"""Full audit log for local debugging."""

from __future__ import annotations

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


def _redact_text(value: str) -> str:
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub("[REDACTED]", value)
    return value


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in _SENSITIVE_KEYS or lowered.endswith("_api_key"):
                cleaned[str(key)] = "[REDACTED]"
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
    """Write temp JSONL and mirror to stdout for Harbor serve.log capture."""

    def __init__(
        self,
        run_id: str,
        enabled: bool = False,
        path: Path | None = None,
    ) -> None:
        self.run_id = run_id
        self.enabled = enabled
        # Defaults to the serve-container /tmp, but ASTRAEA_AUDIT_DIR can move it elsewhere;
        # Task-container /tmp and serve-container /tmp are different filesystems.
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
                self._sequence += 1
                record = {
                    "seq": self._sequence,
                    "ts": time.time(),
                    "run_id": self.run_id,
                    "event": name,
                    "data": redact(jsonable(data)),
                }
                line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
                logger.info("ASTRAEA_AUDIT=%s", line)
        except Exception:
            logger.exception("Full audit write failed: %s", name)
