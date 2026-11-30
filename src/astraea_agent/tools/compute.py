"""Task-container Python execution with compact, auditable receipts."""
from __future__ import annotations

import base64
import json
import time
import uuid
from typing import Any

from ..security import CommandPolicy
from .registry import ToolContext, ToolExecutionError

COMPUTE_ROOT = "/tmp/astraea_compute"
_DEFAULT_OUTPUT_CHARS = 20_000
_MAX_SCRIPT_CHARS = 200_000

RUN_PYTHON_SCHEMA = {
    "type": "object",
    "properties": {
        "script": {
            "type": "string",
            "minLength": 1,
            "description": "Python source to execute inside the task container.",
        },
        "timeout_sec": {
            "type": "integer",
            "minimum": 1,
            "maximum": 3600,
            "description": "Optional execution timeout; capped by the task exec limit.",
        },
    },
    "required": ["script"],
    "additionalProperties": False,
}


def _last_json_value(output: str) -> Any | None:
    decoder = json.JSONDecoder()
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if not stripped or stripped[0] not in "[{":
            continue
        try:
            value, _ = decoder.raw_decode(stripped)
        except json.JSONDecodeError:
            continue
        return value
    return None


def _tail(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[-limit:]


async def execute_python_script(
    script: str,
    ctx: ToolContext,
    *,
    timeout_sec: int | None = None,
    output_chars: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """Write and execute a script through the PLE task-container transport."""
    if not script.strip():
        raise ValueError("script must not be empty")
    if len(script) > _MAX_SCRIPT_CHARS:
        raise ValueError(f"script exceeds {_MAX_SCRIPT_CHARS} characters")
    requested_timeout = min(
        int(timeout_sec or ctx.exec_timeout_sec),
        int(ctx.exec_timeout_sec),
    )
    timeout = ctx.budget.clipped_timeout(max(1, requested_timeout), reserve=2)
    script_path = ctx.path_policy.normalize(
        f"{COMPUTE_ROOT}/{uuid.uuid4().hex}.py"
    )
    payload = base64.b64encode(script.encode("utf-8")).decode("ascii")
    written = await ctx.transport.request(
        {
            "type": "write_file",
            "path": script_path,
            "content_b64": payload,
            "append": False,
        }
    )
    if not written.get("ok"):
        raise RuntimeError(f"could not stage Python script: {written.get('error', 'write failed')}")

    command = f"python3 {script_path}"
    CommandPolicy.check(command, ctx.path_policy)
    started = time.monotonic()
    result = await ctx.transport.request(
        {"type": "exec", "command": command, "timeout_sec": timeout}
    )
    ctx.read_cache.invalidate()
    duration = time.monotonic() - started
    raw_output = str(result.get("output") or "")
    exit_code = result.get("exit_code")
    timed_out = bool(result.get("timed_out"))
    transport_ok = bool(result.get("ok", True))
    parsed = _last_json_value(raw_output)
    limit = max(1000, int(output_chars or _DEFAULT_OUTPUT_CHARS))
    envelope = {
        "ok": transport_ok and exit_code == 0 and not timed_out,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "result": parsed,
        "output_tail": _tail(raw_output, limit),
    }
    metadata = {
        "script_path": script_path,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": round(duration, 6),
        "output_chars": len(raw_output),
        "output_truncated": len(raw_output) > limit,
        "result_found": parsed is not None,
    }
    ctx.observer.audit_event(
        "compute.execution",
        script_path=script_path,
        timeout_sec=timeout,
        duration_sec=duration,
        exit_code=exit_code,
        timed_out=timed_out,
        raw_output=raw_output,
        metadata=metadata,
    )
    content = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
    if not envelope["ok"]:
        raise ToolExecutionError(
            content,
            metadata=metadata,
            error_name="PYTHON_EXECUTION_FAILED",
        )
    return content, metadata


async def run_python(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    return await execute_python_script(
        str(args["script"]),
        ctx,
        timeout_sec=args.get("timeout_sec"),
        output_chars=ctx.settings.max_compute_output_chars,
    )
