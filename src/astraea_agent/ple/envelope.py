"""PLE task message parsing and boundary validation."""

from __future__ import annotations

import json

from pydantic import ValidationError

from ..contracts import TaskEnvelope


class EnvelopeError(ValueError):
    """Invalid task envelope."""


def parse_task_message(raw: str | bytes) -> TaskEnvelope:
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EnvelopeError(f"Task message is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise EnvelopeError("Task message must be a JSON object")
    try:
        return TaskEnvelope.model_validate(payload)
    except ValidationError as exc:
        raise EnvelopeError(f"Task envelope validation failed: {exc}") from exc
