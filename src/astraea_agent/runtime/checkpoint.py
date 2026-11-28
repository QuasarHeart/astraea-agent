"""Durable task-state checkpoints for recovery and diagnostics."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import tempfile
import time
from dataclasses import asdict, fields, is_dataclass
from pathlib import Path
from typing import Any, get_args, get_origin, get_type_hints

from pydantic import BaseModel

from ..state import TaskState

_MAX_CHECKPOINTS = 8


def _json_default(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump()
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    raise TypeError(f"Cannot checkpoint {type(value).__name__}")


def state_to_dict(state: TaskState) -> dict[str, Any]:
    return json.loads(json.dumps(asdict(state), default=_json_default, ensure_ascii=False))


def _restore_value(annotation: Any, value: Any) -> Any:
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is dict and len(args) == 2 and value is not None:
        return {
            _restore_value(args[0], key): _restore_value(args[1], item)
            for key, item in value.items()
        }
    if origin is list and len(args) == 1 and value is not None:
        return [_restore_value(args[0], item) for item in value]
    if origin is tuple and len(args) == 1 and value is not None:
        return tuple(_restore_value(args[0], item) for item in value)
    if isinstance(annotation, type) and is_dataclass(annotation):
        return _restore_dataclass(annotation, value)
    if isinstance(annotation, type) and issubclass(annotation, BaseModel) and value is not None:
        return annotation.model_validate(value)
    return value


def _restore_dataclass(cls: type[Any], payload: dict[str, Any]) -> Any:
    hints = get_type_hints(cls)
    values: dict[str, Any] = {}
    for item in fields(cls):
        if item.name in payload:
            values[item.name] = _restore_value(hints.get(item.name, Any), payload[item.name])
    return cls(**values)


def state_from_dict(payload: dict[str, Any]) -> TaskState:
    return _restore_dataclass(TaskState, payload)


class TaskCheckpointStore:
    """SQLite-backed checkpoint history; failures never block the main run."""

    def __init__(self, session: str, directory: str | None = None) -> None:
        root = Path(directory or os.environ.get("ASTRAEA_CHECKPOINT_DIR") or tempfile.gettempdir())
        root = root / "astraea-checkpoints"
        root.mkdir(parents=True, exist_ok=True)
        name = hashlib.sha256(session.encode("utf-8")).hexdigest()[:24] + ".sqlite3"
        self.path = root / name
        self._connection = sqlite3.connect(self.path, check_same_thread=False)
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS checkpoints ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "phase TEXT NOT NULL, created_at REAL NOT NULL, payload TEXT NOT NULL)"
        )
        self._connection.commit()

    def save(self, state: TaskState, phase: str | None = None) -> None:
        payload = json.dumps(
            state_to_dict(state), ensure_ascii=False, separators=(",", ":")
        )
        with self._connection:
            self._connection.execute(
                "INSERT INTO checkpoints(phase, created_at, payload) VALUES (?, ?, ?)",
                (phase or state.current_phase, time.time(), payload),
            )
            self._connection.execute(
                "DELETE FROM checkpoints WHERE id NOT IN ("
                "SELECT id FROM checkpoints ORDER BY id DESC LIMIT ?)",
                (_MAX_CHECKPOINTS,),
            )

    def load_latest(self) -> TaskState | None:
        row = self._connection.execute(
            "SELECT payload FROM checkpoints ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        try:
            return state_from_dict(json.loads(row[0]))
        except (TypeError, ValueError, json.JSONDecodeError):
            return None

    def latest_phase(self) -> str | None:
        row = self._connection.execute(
            "SELECT phase FROM checkpoints ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return str(row[0]) if row else None

    def close(self) -> None:
        self._connection.close()


async def save_checkpoint(
    store: TaskCheckpointStore | None,
    state: TaskState,
    observer: Any,
    phase: str | None = None,
) -> None:
    if store is None:
        return
    try:
        await asyncio.to_thread(store.save, state, phase)
        observer.audit_event("task.checkpoint_saved", phase=phase or state.current_phase)
    except Exception as exc:
        observer.audit_event(
            "task.checkpoint_failed", error=f"{type(exc).__name__}: {exc}"
        )
