"""测试用假评测端、假模型和假传输。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import shlex
from types import SimpleNamespace
from typing import Any

from astraea_agent.contracts import ModelTurn


class FakeWebSocket:
    def __init__(self) -> None:
        self.incoming: asyncio.Queue[Any] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self) -> Any:
        item = await self.incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item

    def __aiter__(self):
        return self

    async def __anext__(self):
        item = await self.incoming.get()
        if item is None:
            raise StopAsyncIteration
        return item

    async def close(self) -> None:
        self.closed = True
        await self.incoming.put(None)


class FakeStream:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = iter(chunks)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._chunks)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def close(self) -> None:
        self.closed = True


def text_chunk(text: str, finish_reason: str | None = None) -> Any:
    return SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(content=text, tool_calls=None),
                finish_reason=finish_reason,
            )
        ],
    )


def reasoning_chunk(text: str, finish_reason: str | None = None) -> Any:
    return SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=None,
                    reasoning_content=text,
                ),
                finish_reason=finish_reason,
            )
        ],
    )


def tool_chunk(
    call_id: str,
    name: str,
    arguments: dict[str, Any],
    finish_reason: str | None = "tool_calls",
) -> Any:
    return SimpleNamespace(
        usage=None,
        choices=[
            SimpleNamespace(
                delta=SimpleNamespace(
                    content=None,
                    tool_calls=[
                        SimpleNamespace(
                            index=0,
                            id=call_id,
                            function=SimpleNamespace(
                                name=name,
                                arguments=json.dumps(arguments, ensure_ascii=False),
                            ),
                        )
                    ],
                ),
                finish_reason=finish_reason,
            )
        ],
    )


class ScriptedModelClient:
    def __init__(self, turns: list[ModelTurn]) -> None:
        self.turns = list(turns)
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    async def create(self, **kwargs: Any) -> FakeStream:
        self.calls.append(kwargs)
        if not self.turns:
            raise AssertionError("假模型调用次数超出脚本")
        turn = self.turns.pop(0)
        chunks: list[Any] = []
        if turn.reasoning_content:
            chunks.append(reasoning_chunk(turn.reasoning_content))
        if turn.text:
            chunks.append(text_chunk(turn.text))
        for call_index, call in enumerate(turn.tool_calls):
            chunk = tool_chunk(call.id, call.name, call.arguments)
            chunk.choices[0].delta.tool_calls[0].index = call_index
            chunks.append(chunk)
        if not chunks:
            chunks.append(text_chunk(""))
        chunks[-1].choices[0].finish_reason = turn.finish_reason or (
            "tool_calls" if turn.tool_calls else "stop"
        )
        return FakeStream(chunks)


class FakeTransport:
    def __init__(self, workdir: str = "/app") -> None:
        self.workdir = workdir
        self.files: dict[str, bytes] = {"/app/input.txt": b"engineering input\n"}
        self.requests: list[dict[str, Any]] = []
        self.usage_messages: list[dict[str, Any]] = []
        self.logs: list[str] = []
        self.done_messages: list[str] = []
        self.error_messages: list[str] = []
        self.cancelled = asyncio.Event()
        self.cancel_reason: str | None = None

    async def request(
        self, payload: dict[str, Any], timeout_sec: float | None = None
    ) -> dict[str, Any]:
        self.requests.append(payload)
        kind = payload.get("type")
        if kind == "exec":
            command = payload.get("command", "")
            if command.startswith("find "):
                return {
                    "exit_code": 0,
                    "output": (
                        "d\t/app\t0\t1700000000.0\n"
                        "f\t/app/input.txt\t18\t1700000000.0\n"
                        "f\t/app/README_REV2.md\t120\t1700000001.0\n"
                    ),
                    "truncated": False,
                }
            if command.startswith("realpath -m"):
                return {
                    "exit_code": 0,
                    "output": command.split("--", 1)[1].strip(),
                    "truncated": False,
                }
            if command.startswith("mv -f"):
                parts = command.split()
                source = parts[-2]
                target = parts[-1]
                self.files[target] = self.files.pop(source)
                return {"exit_code": 0, "output": "", "truncated": False}
            if command.startswith("rm -f"):
                return {"exit_code": 0, "output": "", "truncated": False}
            if command.startswith("test -f"):
                parts = shlex.split(command.split("&&", 1)[0])
                path = parts[parts.index("-f") + 1]
                if path in self.files:
                    return {
                        "exit_code": 0,
                        "output": str(len(self.files[path])),
                        "truncated": False,
                    }
                return {"exit_code": 1, "output": "", "truncated": False}
            if command.startswith("stat -c"):
                path = shlex.split(command)[-1]
                if path in self.files:
                    return {
                        "exit_code": 0,
                        "output": str(len(self.files[path])),
                        "truncated": False,
                    }
                return {"exit_code": 1, "output": "", "truncated": False}
            if command.startswith("sha256sum"):
                path = shlex.split(command)[-1]
                if path in self.files:
                    digest = hashlib.sha256(self.files[path]).hexdigest()
                    return {
                        "exit_code": 0,
                        "output": f"{digest}  {path}\n",
                        "truncated": False,
                    }
                return {"exit_code": 1, "output": "", "truncated": False}
            return {"exit_code": 0, "output": "ok\n", "truncated": False}
        if kind == "read_file":
            path = payload["path"]
            if path not in self.files:
                return {"ok": False, "error": "missing"}
            data = self.files[path]
            return {
                "ok": True,
                "content_b64": base64.b64encode(data).decode("ascii"),
                "size": len(data),
                "truncated": False,
            }
        if kind == "write_file":
            path = payload["path"]
            data = base64.b64decode(payload.get("content_b64", ""))
            if payload.get("append"):
                self.files[path] = self.files.get(path, b"") + data
            else:
                self.files[path] = data
            return {"ok": True, "size": len(self.files[path])}
        if kind == "http":
            return {"ok": True, "status": 200, "headers": {}, "body_b64": ""}
        raise AssertionError(f"未处理的请求类型: {kind}")

    async def usage(self, *args: Any, **kwargs: Any) -> None:
        self.usage_messages.append(kwargs or {"args": args})

    async def log(self, text: str) -> None:
        self.logs.append(text)

    async def done(self, final_message: str) -> None:
        self.done_messages.append(final_message)

    async def error(self, message: str) -> None:
        self.error_messages.append(message)
