"""Workspace effect probing and shell-command classification for action gates."""

from __future__ import annotations

import json
import shlex
from typing import Any, Literal

CommandEffect = Literal["read_only", "mutating", "unknown"]

_READ_ONLY_COMMANDS = {
    "cat",
    "cut",
    "echo",
    "egrep",
    "fgrep",
    "file",
    "find",
    "grep",
    "head",
    "ls",
    "printf",
    "pwd",
    "sed",
    "sort",
    "stat",
    "tail",
    "uniq",
    "wc",
}
_MUTATING_COMMANDS = {
    "bash",
    "chmod",
    "chown",
    "cp",
    "dd",
    "install",
    "ln",
    "mkdir",
    "mv",
    "python",
    "python3",
    "rm",
    "sh",
    "tee",
    "touch",
}
_REDIRECTS = {">", ">>", "1>", "2>", "2>>", "&>", "|&"}

_PROBE_SCRIPT = r"""
import hashlib, json, os, stat
roots = list(dict.fromkeys([*{extra_roots!r}, {workdir!r}]))
skip = {".git", "__pycache__", "node_modules", ".astraea_snapshots"}
out = {}
count = 0
for root in roots:
    if not os.path.isdir(root):
        continue
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for name in sorted(files):
            if count >= 2000:
                break
            path = os.path.join(current, name)
            try:
                stat_result = os.lstat(path)
                if not stat.S_ISREG(stat_result.st_mode):
                    continue
            except OSError:
                continue
            count += 1
            digest = ""
            if stat_result.st_size <= 20 * 1024 * 1024:
                try:
                    h = hashlib.sha256()
                    with open(path, "rb") as handle:
                        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                            h.update(chunk)
                    digest = h.hexdigest()
                except OSError:
                    digest = "unreadable"
            out[path] = f"{stat_result.st_size}:{stat_result.st_mtime_ns}:{digest}"
print(json.dumps(out, ensure_ascii=False, separators=(",", ":")))
"""


def classify_command(command: str) -> CommandEffect:
    """Conservative shell classification; workspace diff remains authoritative."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return "unknown"
    if not tokens:
        return "unknown"
    if any(token in _REDIRECTS or token.startswith(">") for token in tokens):
        return "mutating"
    commands: list[str] = []
    expect_command = True
    for token in tokens:
        if token in {";", "&&", "||", "|", "&"}:
            expect_command = True
            continue
        if expect_command:
            if token in {"!", "command", "builtin", "then", "do"}:
                continue
            commands.append(token)
            expect_command = False
    if not commands:
        return "unknown"
    if any(name in _MUTATING_COMMANDS for name in commands):
        return "mutating"
    if all(name in _READ_ONLY_COMMANDS for name in commands):
        return "read_only"
    return "unknown"


def changed_nonempty_paths(
    before: dict[str, str] | None, after: dict[str, str] | None
) -> list[str]:
    """Return new or modified files that still contain at least one byte."""
    if before is None or after is None:
        return []
    changed: list[str] = []
    for path, fingerprint in after.items():
        previous = before.get(path)
        if previous == fingerprint:
            continue
        try:
            size = int(fingerprint.split(":", 1)[0])
        except ValueError:
            continue
        if size <= 0:
            continue
        if previous is not None:
            before_parts = previous.split(":", 2)
            after_parts = fingerprint.split(":", 2)
            if len(before_parts) == len(after_parts) == 3:
                before_digest = before_parts[2]
                after_digest = after_parts[2]
                if (
                    before_digest
                    and before_digest != "unreadable"
                    and before_parts[0] == after_parts[0]
                    and before_digest == after_digest
                ):
                    # mtime alone is not an artifact change (for example touch).
                    continue
        changed.append(path)
    return sorted(changed)


class WorkspaceEffectProbe:
    """Best-effort workspace fingerprint used to validate Baseline actions."""

    def __init__(self, observer: Any | None = None) -> None:
        self.observer = observer

    async def fingerprint(
        self, ctx: Any, workdir: str, extra_roots: list[str] | None = None
    ) -> dict[str, str] | None:
        def failed(reason: str, **details: Any) -> dict[str, str] | None:
            if self.observer is not None:
                self.observer.audit_event(
                    "workspace_effect.probe_failed", reason=reason, **details
                )
            return None

        roots = list(dict.fromkeys(["/tmp/astraea_work", *(extra_roots or [])]))
        script = _PROBE_SCRIPT.replace("{workdir!r}", repr(workdir)).replace(
            "{extra_roots!r}", repr(roots)
        )
        command = f"python3 -c {shlex.quote(script)}"
        try:
            result = await ctx.transport.request(
                {"type": "exec", "command": command, "timeout_sec": 30},
                timeout_sec=ctx.budget.clipped_timeout(35),
            )
        except Exception as exc:
            return failed(
                "transport_error",
                error=f"{type(exc).__name__}: {exc}",
            )
        if result.get("exit_code") != 0:
            return failed(
                "non_zero_exit",
                exit_code=result.get("exit_code"),
                output_tail=str(result.get("output", ""))[-500:],
            )
        output = str(result.get("output", "")).strip()
        if not output:
            return failed("empty_output")
        try:
            payload = json.loads(output.splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return failed("invalid_json", output_tail=output[-500:])
        if not isinstance(payload, dict):
            return failed("invalid_payload", payload_type=type(payload).__name__)
        return {str(path): str(value) for path, value in payload.items()}
