"""Read-only command tool for independent verification."""
from __future__ import annotations

import shlex
from typing import Any

from ..runtime import WorkspaceEffectProbe, changed_nonempty_paths
from ..security import CommandPolicy
from .registry import ToolContext, ToolExecutionError

VERIFIER_COMMAND_SCHEMA = {
    "type": "object",
    "properties": {
        "command": {"type": "string", "minLength": 1},
        "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 600, "default": 120},
    },
    "required": ["command"],
    "additionalProperties": False,
}

_MUTATING_COMMANDS = {
    "chmod",
    "chown",
    "cp",
    "dd",
    "install",
    "ln",
    "mkdir",
    "mv",
    "rm",
    "rmdir",
    "tee",
    "touch",
    "truncate",
}


def _check_verification_command(command: str, ctx: ToolContext) -> None:
    CommandPolicy.check(command, ctx.path_policy)
    if "`" in command or "$(" in command:
        raise ValueError("Command substitution is not allowed in read-only verification")
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError as exc:
        raise ValueError("Verification command could not be tokenized") from exc
    if any(token.startswith(">") or token in {"<", "<<", "<<<"} for token in tokens):
        raise ValueError("Shell redirection is not allowed in read-only verification")
    expect_command = True
    for token in tokens:
        if token in {";", "&&", "||", "|", "&"}:
            expect_command = True
            continue
        if not expect_command:
            continue
        if token in {"!", "command", "builtin", "then", "do"}:
            continue
        name = token.rsplit("/", 1)[-1]
        if name in _MUTATING_COMMANDS:
            raise ValueError(f"Mutating command is not allowed in verification: {name}")
        if name == "sed" and "-i" in tokens:
            raise ValueError("In-place sed is not allowed in read-only verification")
        if name == "perl" and any(item.startswith("-i") for item in tokens):
            raise ValueError("In-place perl is not allowed in read-only verification")
        expect_command = False


async def run_verifier_command(
    args: dict[str, Any], ctx: ToolContext
) -> tuple[str, dict[str, Any]]:
    command = str(args["command"])
    _check_verification_command(command, ctx)
    timeout = min(
        int(args.get("timeout_sec", 120)),
        ctx.exec_timeout_sec,
        int(ctx.budget.clipped_timeout(600)),
    )
    exec_command = f"cd -- {shlex.quote(ctx.state.workdir)} && ({command})"
    ctx.read_cache.invalidate()
    probe = WorkspaceEffectProbe()
    before = await probe.fingerprint(ctx, ctx.state.workdir)
    result = await ctx.transport.request(
        {"type": "exec", "command": exec_command, "timeout_sec": timeout},
        timeout_sec=ctx.budget.clipped_timeout(timeout + 5),
    )
    output = str(result.get("output", ""))
    after = await probe.fingerprint(ctx, ctx.state.workdir)
    changed_paths = changed_nonempty_paths(before, after)
    if result.get("truncated"):
        output += "\n...[verification command output truncated]"
    exit_code = result.get("exit_code")
    timed_out = bool(result.get("timed_out"))
    metadata = {
        "exit_code": exit_code,
        "timed_out": timed_out,
        "truncated": bool(result.get("truncated")),
        "verification_command": True,
        "workspace_changed": bool(changed_paths),
        "changed_paths": changed_paths[:20],
        "verification_integrity": "failed" if changed_paths else "ok",
    }
    if (
        exit_code != 0
        or timed_out
        or result.get("ok") is False
        or bool(changed_paths)
    ):
        header = (
            f"[verification command exit_code={exit_code} timed_out={timed_out} "
            f"integrity={metadata['verification_integrity']}]\n"
        )
        raise ToolExecutionError(
            header + output,
            metadata=metadata,
            error_name="VERIFIER_COMMAND_FAILED",
        )
    return output, metadata
