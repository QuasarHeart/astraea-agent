"""PLE task 消息解析与边界校验。"""

from __future__ import annotations

import json

from pydantic import ValidationError

from ..contracts import TaskEnvelope


class EnvelopeError(ValueError):
    """任务信封不合法。"""


def parse_task_message(raw: str | bytes) -> TaskEnvelope:
    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        payload = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EnvelopeError(f"任务消息不是合法 UTF-8 JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise EnvelopeError("任务消息必须是 JSON 对象")
    try:
        return TaskEnvelope.model_validate(payload)
    except ValidationError as exc:
        raise EnvelopeError(f"任务信封校验失败: {exc}") from exc
