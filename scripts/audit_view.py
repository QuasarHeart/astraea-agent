#!/usr/bin/env python3
"""查看 ASTRAEA_AUDIT JSONL 或从 serve.log 提取的审计事件。"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

MARKER = "ASTRAEA_AUDIT="


def parse_record(line: str) -> dict[str, Any] | None:
    if MARKER in line:
        line = line.split(MARKER, 1)[1].strip()
    try:
        value = json.loads(line)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def iter_records(path: Path) -> Iterator[dict[str, Any]]:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            record = parse_record(line)
            if record is not None:
                yield record


def follow(path: Path) -> Iterator[dict[str, Any]]:
    yield from iter_records(path)
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        handle.seek(0, 2)
        while True:
            line = handle.readline()
            if line:
                record = parse_record(line)
                if record is not None:
                    yield record
                continue
            time.sleep(0.25)


def preview(value: Any, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = text.replace("\n", " ")
    return text if len(text) <= limit else text[:limit] + "…"


def summarize(name: str, data: dict[str, Any], limit: int) -> str:
    if name == "audit.started":
        return f"path={data.get('path')} raw_stream={data.get('raw_stream')}"
    if name == "task.received":
        envelope = data.get("envelope", {})
        instruction = preview(envelope.get("instruction", ""), limit)
        return f"session={envelope.get('session')} instruction={instruction}"
    if name == "phase.changed":
        return f"{data.get('previous')} -> {data.get('phase')}"
    if name == "model.request":
        request = data.get("request", {})
        messages = request.get("messages", [])
        tools = request.get("tools", [])
        last_user = next((m for m in reversed(messages) if m.get("role") == "user"), {})
        return (
            f"model={data.get('model')} messages={len(messages)} tools={len(tools)} "
            f"last_user={preview(last_user.get('content', ''), limit)}"
        )
    if name == "model.response":
        response = data.get("response", {})
        calls = response.get("tool_calls", [])
        call_names = ", ".join(str(call.get("name")) for call in calls)
        text = preview(response.get("text", ""), limit)
        return f"finish={response.get('finish_reason')} text={text} tool_calls={call_names or '-'}"
    if name == "model.retry" or name == "model.error":
        return f"attempt={data.get('attempt')} error={preview(data.get('error', ''), limit)}"
    if name == "tool.call":
        call = data.get("call", {})
        return f"{call.get('name')} args={preview(call.get('arguments', {}), limit)}"
    if name == "tool.result":
        result = data.get("result", {})
        content = data.get("raw_content", result.get("content", ""))
        output = preview(content, limit)
        return f"{result.get('name')} ok={result.get('ok')} result={output}"
    if name == "mcp.request":
        payload = preview(data.get("payload", {}), limit)
        return f"{data.get('server')} {data.get('method')} payload={payload}"
    if name == "mcp.response":
        body = preview(data.get("body", ""), limit)
        return f"{data.get('server')} {data.get('method')} status={data.get('status')} body={body}"
    if name == "ple.request":
        payload = data.get("payload", {})
        return f"id={data.get('request_id')} type={payload.get('type')}"
    if name == "ple.result":
        result = data.get("result", {})
        return (
            f"id={data.get('request_id')} type={data.get('payload_type')} "
            f"ok={result.get('ok')}"
        )
    if name == "ple.message":
        payload = data.get("payload", {})
        return f"type={payload.get('type')} {preview(payload, limit)}"
    return preview(data, limit)


def main() -> None:
    parser = argparse.ArgumentParser(description="查看 Astraea 完整审计日志")
    parser.add_argument("path", type=Path, help="审计 JSONL 或 Harbor 的 serve.log")
    parser.add_argument("--follow", action="store_true", help="持续跟踪新事件")
    parser.add_argument("--full", action="store_true", help="打印完整事件数据")
    parser.add_argument("--event", action="append", default=[], help="只显示指定事件，可重复")
    parser.add_argument("--preview-chars", type=int, default=240, help="摘要预览长度")
    args = parser.parse_args()

    records = follow(args.path) if args.follow else iter_records(args.path)
    try:
        for record in records:
            name = str(record.get("event", ""))
            if args.event and name not in args.event:
                continue
            timestamp = datetime.fromtimestamp(float(record.get("ts", 0))).isoformat(
                timespec="seconds"
            )
            data = record.get("data", {})
            if not isinstance(data, dict):
                data = {"value": data}
            if args.full:
                detail = json.dumps(data, ensure_ascii=False, indent=2)
            else:
                detail = summarize(name, data, args.preview_chars)
            print(f"[{timestamp}] #{record.get('seq')} {name}: {detail}", flush=True)
    except KeyboardInterrupt:
        pass
    except FileNotFoundError:
        parser.error(f"文件不存在: {args.path}")


if __name__ == "__main__":
    main()
