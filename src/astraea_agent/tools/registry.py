"""Tool definitions and execution context."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from ..config import Settings
from ..mcp import MCPClient, MCPTool
from ..observability import Observer
from ..ple import PLETransport
from ..runtime import Budget
from ..security import RemotePathPolicy
from ..state import TaskState
from ..state.task_skills import TaskSkillStore

ToolHandler = Callable[[dict[str, Any], "ToolContext"], Awaitable[tuple[str, dict[str, Any]]]]
ToolMode = Literal["read", "write", "state"]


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
    read_counts: dict[tuple[str, int, str, bool, int], int] = field(default_factory=dict)
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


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
