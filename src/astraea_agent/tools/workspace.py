"""Workspace file and command tools."""

from __future__ import annotations

import base64
import hashlib
import shlex
import uuid
from typing import Any

from ..parsing import ArtifactParsingService
from ..security import CommandPolicy
from .registry import ToolContext

_CHUNK_BYTES = 8 * 1024 * 1024
_PARSING = ArtifactParsingService()


def _object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


async def inspect_workspace(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    path = ctx.path_policy.normalize(str(args.get("path", ".")))
    max_entries = max(1, min(int(args.get("max_entries", 200)), 1000))
    command = (
        f"find {shlex.quote(path)} -maxdepth 2 -printf '%y %p %s bytes\\n' "
        f"2>/dev/null | head -n {max_entries}"
    )
    CommandPolicy.check(command)
    result = await ctx.transport.request(
        {"type": "exec", "command": command, "timeout_sec": 60},
        timeout_sec=ctx.budget.clipped_timeout(60),
    )
    output = str(result.get("output", ""))
    return output, {
        "exit_code": result.get("exit_code"),
        "truncated": result.get("truncated", False),
    }


async def read_file(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    path = ctx.path_policy.normalize(str(args["path"]))
    path = await _resolve_remote(path, ctx)
    max_bytes = max(1, min(int(args.get("max_bytes", 512 * 1024)), 10 * 1024 * 1024))
    result = await ctx.transport.request(
        {"type": "read_file", "path": path},
        timeout_sec=ctx.budget.clipped_timeout(120),
    )
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error", "File read failed")))
    full_raw = base64.b64decode(result.get("content_b64", ""))
    digest = hashlib.sha256(full_raw).hexdigest()
    artifact = await _PARSING.parse_async(path, full_raw)
    if result.get("truncated"):
        artifact.status = "partial"
        artifact.warnings.append(
            "PLE read result truncated; SHA256 covers only the returned prefix"
        )
        artifact.metadata["truncated"] = True
        artifact.metadata["sha256_scope"] = "prefix"
        artifact.metadata["remote_size"] = result.get("size")
        artifact.size = int(result.get("size") or len(full_raw))
    raw = full_raw[:max_bytes]
    if artifact.kind == "text" and artifact.status in {"complete", "partial"}:
        text = raw.decode("utf-8", errors="replace")
    else:
        text = artifact.render_text(limit=max_bytes)
    artifact_metadata = artifact.tool_metadata()
    evidence = ctx.state.add_evidence(
        "file",
        path,
        f"Read file {path}, kind {artifact.kind}, status {artifact.status},"
        f"size {result.get('size')} bytes, SHA256 {digest}",
        metadata={
            "path": path,
            "size": result.get("size"),
            "sha256": digest,
            "artifact": artifact_metadata["artifact"],
        },
    )
    evidence.sha256 = digest
    return text, {
        "path": path,
        "size": result.get("size"),
        "sha256": digest,
        **artifact_metadata,
    }


async def _resolve_remote(path: str, ctx: ToolContext) -> str:
    command = ctx.path_policy.realpath_command(path)
    result = await ctx.transport.request(
        {"type": "exec", "command": command, "timeout_sec": 30},
        timeout_sec=ctx.budget.clipped_timeout(30),
    )
    if result.get("exit_code") != 0:
        raise RuntimeError(f"Remote path resolution failed: {result.get('output', '')}")
    return ctx.path_policy.normalize(str(result.get("output", "")).strip())


async def write_file(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    path = await _resolve_remote(str(args["path"]), ctx)
    content = str(args["content"])
    data = content.encode("utf-8")
    if len(data) > ctx.max_write_bytes:
        raise ValueError(f"Single write exceeds the task limit {ctx.max_write_bytes} bytes")
    chunk_bytes = min(_CHUNK_BYTES, ctx.max_write_bytes)
    append = bool(args.get("append", False))
    temp_path = f"{path}.astraea-{uuid.uuid4().hex}.tmp"
    write_path = path if append else temp_path
    try:
        for offset in range(0, len(data), chunk_bytes):
            chunk = data[offset : offset + chunk_bytes]
            # First chunk decides truncate-vs-create; later chunks must append.
            chunk_append = append or offset > 0
            result = await ctx.transport.request(
                {
                    "type": "write_file",
                    "path": write_path,
                    "content_b64": base64.b64encode(chunk).decode("ascii"),
                    "append": chunk_append,
                },
                timeout_sec=ctx.budget.clipped_timeout(120),
            )
            if not result.get("ok"):
                raise RuntimeError(str(result.get("error", "File write failed")))
        if not append and data:
            move_command = f"mv -f -- {shlex.quote(temp_path)} {shlex.quote(path)}"
            move = await ctx.transport.request(
                {"type": "exec", "command": move_command, "timeout_sec": 30},
                timeout_sec=ctx.budget.clipped_timeout(30),
            )
            if move.get("exit_code") != 0:
                raise RuntimeError(f"File replace failed: {move.get('output', '')}")
        elif not append:
            empty = await ctx.transport.request(
                {
                    "type": "write_file",
                    "path": temp_path,
                    "content_b64": "",
                    "append": False,
                },
                timeout_sec=ctx.budget.clipped_timeout(30),
            )
            if not empty.get("ok"):
                raise RuntimeError(str(empty.get("error", "Empty-file write failed")))
            move_command = f"mv -f -- {shlex.quote(temp_path)} {shlex.quote(path)}"
            move = await ctx.transport.request(
                {"type": "exec", "command": move_command, "timeout_sec": 30},
                timeout_sec=ctx.budget.clipped_timeout(30),
            )
            if move.get("exit_code") != 0:
                raise RuntimeError(f"File replace failed: {move.get('output', '')}")
    except Exception:
        if not append:
            try:
                await ctx.transport.request(
                    {
                        "type": "exec",
                        "command": f"rm -f -- {shlex.quote(temp_path)}",
                        "timeout_sec": 10,
                    },
                    timeout_sec=ctx.budget.clipped_timeout(10),
                )
            except Exception:
                pass
        raise

    metadata = await refresh_delivery_metadata(path, ctx)
    return f"Wrote {path}, size {metadata['size']} bytes", metadata


async def refresh_delivery_metadata(path: str, ctx: ToolContext) -> dict[str, Any]:
    """Re-read the full file to produce final fingerprints and parse metadata."""

    path = await _resolve_remote(path, ctx)
    stat_result = await ctx.transport.request(
        {
            "type": "exec",
            "command": f"stat -c '%s' -- {shlex.quote(path)}",
            "timeout_sec": 30,
        },
        timeout_sec=ctx.budget.clipped_timeout(30),
    )
    hash_result = await ctx.transport.request(
        {
            "type": "exec",
            "command": f"sha256sum -- {shlex.quote(path)}",
            "timeout_sec": 30,
        },
        timeout_sec=ctx.budget.clipped_timeout(30),
    )
    if stat_result.get("exit_code") != 0 or hash_result.get("exit_code") != 0:
        raise RuntimeError("Cannot obtain delivery size or SHA256")
    try:
        remote_size = int(str(stat_result.get("output", "")).strip())
    except ValueError as exc:
        raise RuntimeError("Delivery file size is not an integer") from exc
    remote_hash = str(hash_result.get("output", "")).strip().split()[0]

    read_result = await ctx.transport.request(
        {"type": "read_file", "path": path},
        timeout_sec=ctx.budget.clipped_timeout(120),
    )
    if read_result.get("ok"):
        raw = base64.b64decode(read_result.get("content_b64", ""))
        artifact = await _PARSING.parse_async(path, raw)
        if read_result.get("truncated"):
            artifact.status = "partial"
            artifact.warnings.append("Full-file read truncated; parsing covers only the prefix")
            artifact.metadata["truncated"] = True
            artifact.metadata["sha256_scope"] = "prefix"
        else:
            artifact.sha256 = remote_hash
        artifact.size = remote_size
    else:
        artifact = _PARSING.parse(path, b"")
        artifact.path = path
        artifact.status = "failed"
        artifact.size = remote_size
        artifact.sha256 = remote_hash
        artifact.warnings.append("File fingerprint obtained but content read failed")

    metadata = {
        "path": path,
        "size": remote_size,
        "sha256": remote_hash,
        **artifact.tool_metadata(),
    }
    ctx.state.mark_delivery(
        path,
        size=remote_size,
        sha256=remote_hash,
        metadata=metadata,
    )
    return metadata


async def run_command(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    command = str(args["command"])
    CommandPolicy.check(command, ctx.path_policy)
    timeout = min(
        int(args.get("timeout_sec", 120)),
        ctx.exec_timeout_sec,
        int(ctx.budget.clipped_timeout(600)),
    )
    result = await ctx.transport.request(
        {"type": "exec", "command": command, "timeout_sec": timeout},
        timeout_sec=ctx.budget.clipped_timeout(timeout + 5),
    )
    output = str(result.get("output", ""))
    if result.get("truncated"):
        output += "\n...[command output truncated by evaluator]"
    if result.get("exit_code") != 0 or result.get("timed_out"):
        raise RuntimeError(
            "Command failed: "
            f"exit_code={result.get('exit_code')} "
            f"timed_out={result.get('timed_out')}\n{output}"
        )
    return output, {
        "exit_code": result.get("exit_code"),
        "truncated": result.get("truncated", False),
    }


async def update_task_state(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    update = args.get("update")
    if not isinstance(update, dict):
        raise ValueError("update must be an object")
    ctx.state.apply_update(update)
    return "Task state updated", {
        "constraints": len(ctx.state.constraints),
        "deliveries": len(ctx.state.deliveries),
    }


INSPECT_SCHEMA = _object_schema(
    {
        "path": {"type": "string", "default": "."},
        "max_entries": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 200},
    },
    [],
)
READ_SCHEMA = _object_schema(
    {
        "path": {"type": "string", "minLength": 1},
        "max_bytes": {"type": "integer", "minimum": 1, "maximum": 10_485_760, "default": 524_288},
    },
    ["path"],
)
WRITE_SCHEMA = _object_schema(
    {
        "path": {"type": "string", "minLength": 1},
        "content": {"type": "string"},
        "append": {"type": "boolean", "default": False},
    },
    ["path", "content"],
)
COMMAND_SCHEMA = _object_schema(
    {
        "command": {"type": "string", "minLength": 1},
        "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 600, "default": 120},
    },
    ["command"],
)
STATE_SCHEMA = _object_schema(
    {
        "update": {
            "type": "object",
            "properties": {
                "contract": {"type": "object"},
                "constraints": {"type": "array", "items": {"type": "object"}},
                "evidence": {"type": "array", "items": {"type": "object"}},
                "plan": {"type": "array", "items": {"type": "object"}},
                "decisions": {"type": "array", "items": {"type": "string"}},
                "calculations": {"type": "array", "items": {"type": "object"}},
                "requirements": {"type": "array", "items": {"type": "object"}},
                "standards": {"type": "array", "items": {"type": "object"}},
                "lessons": {"type": "array", "items": {"type": "object"}},
                "delete_requirements": {"type": "array", "items": {"type": "string"}},
                "delete_standards": {"type": "array", "items": {"type": "string"}},
                "delete_calculations": {"type": "array", "items": {"type": "string"}},
                "deliverables": {"type": "array", "items": {"type": "object"}},
            },
            "additionalProperties": False,
        }
    },
    ["update"],
)
