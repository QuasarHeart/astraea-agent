"""元数据优先的可观测性实现。"""

from __future__ import annotations

import logging
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .audit import AuditLogger
from .contracts import Observation

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Event:
    name: str
    run_id: str
    data: dict[str, Any]
    timestamp: float


class Observer:
    """只记录元数据；观测失败不会影响 Agent 主流程。"""

    def __init__(
        self,
        run_id: str | None = None,
        capacity: int = 50_000,
        audit_enabled: bool = False,
        audit_path: Path | None = None,
    ) -> None:
        self.run_id = run_id or uuid.uuid4().hex
        self._events: deque[Event] = deque(maxlen=capacity)
        self._sink: Callable[[Event], None] | None = None
        self.audit = AuditLogger(self.run_id, enabled=audit_enabled, path=audit_path)

    def set_sink(self, sink: Callable[[Event], None] | None) -> None:
        self._sink = sink

    def emit(self, name: str, **data: Any) -> None:
        event = Event(name=name, run_id=self.run_id, data=data, timestamp=time.time())
        self._events.append(event)
        try:
            if self._sink is not None:
                self._sink(event)
            logger.info("astraea_event=%s", name, extra={"event_data": data})
        except Exception:
            logger.debug("观测 sink 失败，已忽略", exc_info=True)

    def events(self) -> tuple[Event, ...]:
        return tuple(self._events)

    def observation(self, name: str, **data: Any) -> Observation:
        return Observation(name=name, run_id=self.run_id, data=data)

    def audit_event(self, name: str, **data: Any) -> None:
        self.audit.event(name, **data)


class SecretRedactor:
    """对诊断元数据做保守脱敏。"""

    _keys = ("authorization", "api_key", "apikey", "token", "password", "secret")

    @classmethod
    def clean(cls, data: dict[str, Any]) -> dict[str, Any]:
        cleaned: dict[str, Any] = {}
        for key, value in data.items():
            if any(marker in key.lower() for marker in cls._keys):
                cleaned[key] = "[REDACTED]"
            elif isinstance(value, dict):
                cleaned[key] = cls.clean(value)
            else:
                cleaned[key] = value
        return cleaned
