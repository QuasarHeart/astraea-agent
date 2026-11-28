"""Agent message archive helpers."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import TYPE_CHECKING

from ..contracts import ModelTurn, ToolCall, ToolResult
from ..observability import SecretRedactor

if TYPE_CHECKING:
    from ..tools.executor import ToolExecutor
    from ..tools.registry import ToolContext, ToolRegistry

MAX_TOOL_CALLS_PER_TURN = 20
_ARCHIVE_TOOL_RESULT_CHARS = 12000


def _archive_tool_content(content: str) -> str:
    if len(content) <= _ARCHIVE_TOOL_RESULT_CHARS:
        return content
    head = int(_ARCHIVE_TOOL_RESULT_CHARS * 0.35)
    tail = _ARCHIVE_TOOL_RESULT_CHARS - head - 96
    return (
        content[:head]
        + f"\n...[archive compacted {len(content)} chars; head {head} + tail {tail}]...\n"
        + content[-tail:]
    )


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
    # Vision payloads are projected as separate multimodal blocks; never
    # inline megabytes of base64 into the text preview.
    cleaned.pop("image_b64", None)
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
    return text[:4000] + "...[metadata truncated]" if len(text) > 4000 else text


def _vision_block(result: ToolResult) -> dict | None:
    image_b64 = (result.metadata or {}).get("image_b64")
    if not isinstance(image_b64, str) or not image_b64:
        return None
    mime = str((result.metadata or {}).get("image_mime", "image/png"))
    path = str((result.metadata or {}).get("path", "viewport"))
    return {
        "role": "user",
        "content": [
            {"type": "text", "text": f"[Visual attachment from view_image: {path}]"},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{image_b64}"}},
        ],
    }


async def execute_tool_calls(
    calls: Sequence[ToolCall],
    executor: ToolExecutor,
    context: ToolContext,
    registry: ToolRegistry,
) -> list[ToolResult]:
    """Execute one round of tool calls: read-only calls in parallel,
    writes/state serial, order preserved.

        Parallelism is bounded by ToolContext.read_semaphore (default 4).
        TaskCancelled / BudgetExceeded propagate directly, never converted to tool results.
    """
    results: list[ToolResult] = []
    index = 0
    while index < len(calls):
        call = calls[index]
        try:
            mode = registry.get(call.name).mode
        except ValueError:
            mode = "write"
        if mode != "read":
            results.append(await executor.execute(call, context))
            index += 1
            continue
        batch: list[ToolCall] = []
        while index < len(calls):
            try:
                if registry.get(calls[index].name).mode != "read":
                    break
            except ValueError:
                break
            batch.append(calls[index])
            index += 1
        batch_results = await asyncio.gather(*(executor.execute(item, context) for item in batch))
        results.extend(batch_results)
    return results


def append_skipped_tool_results(
    messages: list[dict], calls: Sequence[ToolCall], reason: str
) -> None:
    """Pad skipped tool calls with failure results so every tool_call has a paired tool message."""
    for call in calls:
        append_tool_result(
            messages,
            ToolResult(
                tool_call_id=call.id, name=call.name, ok=False, content=f"Skipped: {reason}"
            ),
        )


def append_tool_results_batch(messages: list[dict], results: Sequence[ToolResult]) -> None:
    """Append a full turn of tool results, then any vision blocks.

    Vision blocks are deferred until after the last tool message so the
    assistant(tool_calls) -> tool* pairing stays contiguous for strict
    providers.
    """
    visions: list[dict] = []
    for result in results:
        prefix = "" if result.ok else "[tool failed] "
        content = prefix + _archive_tool_content(result.content)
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
        vision = _vision_block(result)
        if vision is not None:
            visions.append(vision)
    messages.extend(visions)


def append_tool_result(messages: list[dict], result: ToolResult) -> None:
    prefix = "" if result.ok else "[tool failed] "
    content = prefix + _archive_tool_content(result.content)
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
    vision = _vision_block(result)
    if vision is not None:
        messages.append(vision)
