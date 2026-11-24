"""Agent 消息归档辅助函数。"""

from __future__ import annotations

import json

from ..contracts import ModelTurn, ToolResult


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


def append_tool_result(messages: list[dict], result: ToolResult) -> None:
    prefix = "" if result.ok else "[工具失败] "
    messages.append(
        {
            "role": "tool",
            "tool_call_id": result.tool_call_id,
            "name": result.name,
            "content": prefix + result.content,
        }
    )
