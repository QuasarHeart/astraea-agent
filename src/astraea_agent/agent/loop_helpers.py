"""Agent 消息归档辅助函数。"""

from __future__ import annotations

import json

from ..contracts import ModelTurn, ToolResult
from ..observability import SecretRedactor


def append_assistant_turn(archive: list[dict], turn: ModelTurn) -> None:
    message: dict = {
        "role": "assistant",
        "content": turn.text or (None if turn.tool_calls else ""),
    }
    if turn.tool_calls:
        message["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in turn.tool_calls
        ]
    archive.append(message)


def _metadata_preview(metadata: dict) -> str:
    cleaned = SecretRedactor.clean(metadata)
    artifact = cleaned.get("artifact")
    if isinstance(artifact, dict):
        cleaned["artifact"] = {
            key: artifact.get(key)
            for key in (
                "path",
                "kind",
                "status",
                "size",
                "sha256",
                "chunk_count",
                "quantities",
                "warnings",
            )
            if key in artifact
        }
        quantities = cleaned["artifact"].get("quantities")
        if isinstance(quantities, list):
            cleaned["artifact"]["quantities"] = quantities[:20]
    text = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
    return text[:4000] + "...[metadata 已截断]" if len(text) > 4000 else text


def append_tool_result(messages: list[dict], result: ToolResult) -> None:
    prefix = "" if result.ok else "[工具失败] "
    content = prefix + result.content
    if result.metadata:
        content += f"\n\n[tool_metadata]\n{_metadata_preview(result.metadata)}"
    messages.append(
        {
            "role": "tool",
            "tool_call_id": result.tool_call_id,
            "name": result.name,
            "content": content,
        }
    )
