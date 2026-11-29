"""Typed contracts shared by the framework and the PLE boundary."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class MCPServer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    transport: Literal["streamable-http"] = "streamable-http"

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("MCP URL must use http or https")
        return value


class TaskLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_timeout_sec: int | None = Field(default=None, ge=1)
    exec_timeout_sec: int = Field(default=600, ge=1)
    max_output_bytes: int = Field(default=100_000, ge=1)
    max_write_bytes: int = Field(default=10_000_000, ge=1)


class TaskEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["task"] = "task"
    protocol: Literal[1] = 1
    session: str = Field(min_length=1)
    instruction: str = Field(min_length=1)
    workdir: str = Field(min_length=1)
    limits: TaskLimits
    mcp_servers: list[MCPServer] = Field(default_factory=list)

    @field_validator("workdir")
    @classmethod
    def validate_workdir(cls, value: str) -> str:
        if not value.startswith("/"):
            raise ValueError("workdir must be an absolute path")
        if "\x00" in value or "\\" in value:
            raise ValueError("workdir contains illegal characters")
        return value.rstrip("/") or "/"


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ModelUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)


class ModelTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = ""
    reasoning_content: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)
    finish_reason: str | None = None
    usage: ModelUsage = Field(default_factory=ModelUsage)


class ToolResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool_call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    ok: bool
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class Quantity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str | None = None
    value: float
    unit: str
    dimension: list[int] = Field(default_factory=list, min_length=7, max_length=7)
    source: str = ""
    confidence: Literal["explicit", "inferred", "unknown"] = "explicit"
    tolerance: float | None = None


class Observation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    run_id: str
    data: dict[str, Any] = Field(default_factory=dict)
