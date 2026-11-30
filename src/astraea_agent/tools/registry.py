"""Tool definitions and execution context."""

from __future__ import annotations

import asyncio
import copy
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from ..config import Settings
from ..contracts import ToolResult
from ..mcp import MCPClient, MCPTool
from ..observability import Observer
from ..ple import PLETransport
from ..runtime import Budget
from ..security import RemotePathPolicy
from ..state import TaskState
from ..state.task_skills import TaskSkillStore

ToolHandler = Callable[[dict[str, Any], "ToolContext"], Awaitable[tuple[str, dict[str, Any]]]]
ToolMode = Literal["read", "write", "state"]


class ToolExecutionError(RuntimeError):
    """A tool ran but reported a domain failure with a preservable receipt."""

    def __init__(
        self,
        content: str,
        *,
        metadata: dict[str, Any] | None = None,
        error_name: str = "TOOL_EXECUTION_FAILED",
    ) -> None:
        super().__init__(content)
        self.content = content
        self.metadata = metadata or {}
        self.error_name = error_name


@dataclass(slots=True)
class ToolBudget:
    max_calls: int
    count: int = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_calls - self.count)

    def consume(self) -> None:
        self.count += 1
        if self.count > self.max_calls:
            from ..runtime import BudgetExceeded

            raise BudgetExceeded("Tool-call budget exhausted")


@dataclass(slots=True)
class CachedRead:
    path: str
    content: str
    metadata: dict[str, Any]


class ReadCache:
    """Bounded task-local cache for identical rendered file reads."""

    def __init__(self, max_entries: int = 64, max_chars: int = 32_000_000) -> None:
        self.max_entries = max(1, max_entries)
        self.max_chars = max(1, max_chars)
        self._items: OrderedDict[str, CachedRead] = OrderedDict()
        self._chars = 0
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, key: str) -> CachedRead | None:
        item = self._items.get(key)
        if item is None:
            return None
        self._items.move_to_end(key)
        return CachedRead(item.path, item.content, copy.deepcopy(item.metadata))

    def put(self, key: str, item: CachedRead) -> None:
        weight = len(item.content)
        if weight > self.max_chars:
            return
        previous = self._items.pop(key, None)
        if previous is not None:
            self._chars -= len(previous.content)
        self._items[key] = CachedRead(item.path, item.content, copy.deepcopy(item.metadata))
        self._chars += weight
        while len(self._items) > self.max_entries or self._chars > self.max_chars:
            _, evicted = self._items.popitem(last=False)
            self._chars -= len(evicted.content)

    def invalidate(self, path: str | None = None) -> None:
        if path is None:
            self._items.clear()
            self._chars = 0
            return
        for key, item in tuple(self._items.items()):
            if item.path == path:
                self._items.pop(key, None)
                self._chars -= len(item.content)

    def lock_for(self, key: str) -> asyncio.Lock:
        return self._locks.setdefault(key, asyncio.Lock())


@dataclass(slots=True)
class ToolContext:
    transport: PLETransport
    state: TaskState
    budget: Budget
    settings: Settings
    observer: Observer
    mcp: MCPClient
    path_policy: RemotePathPolicy
    exec_timeout_sec: int
    max_output_bytes: int
    max_write_bytes: int = 10_000_000
    mcp_read_only_only: bool = False
    mcp_exposed_tools: list[MCPTool] = field(default_factory=list)
    mcp_pending_tools: list[MCPTool] | None = None
    task_skills: TaskSkillStore | None = None
    tool_budget: ToolBudget = field(default_factory=lambda: ToolBudget(1200))
    read_semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(4))
    read_cache: ReadCache = field(default_factory=ReadCache)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    idempotency_cache: dict[str, ToolResult] = field(default_factory=dict)
    idempotency_locks: dict[str, asyncio.Lock] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    description: str
    schema: dict[str, Any]
    handler: ToolHandler
    mode: ToolMode = "read"

    def model_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.schema,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}

    def register(self, tool: ToolDefinition) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool registration: {tool.name}")
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDefinition:
        try:
            return self._tools[name]
        except KeyError as exc:
            raise ValueError(f"Unknown tool: {name}") from exc

    def schemas(self, names: set[str] | None = None) -> list[dict[str, Any]]:
        return [
            tool.model_schema()
            for name, tool in self._tools.items()
            if names is None or name in names
        ]

    def unregister_prefix(self, prefix: str) -> None:
        for name in tuple(self._tools):
            if name.startswith(prefix):
                self._tools.pop(name, None)

    def names(self) -> set[str]:
        return set(self._tools)
