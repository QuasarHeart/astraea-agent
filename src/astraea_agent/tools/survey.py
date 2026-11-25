"""Repository structure and version-signal survey."""

from __future__ import annotations

import shlex
from pathlib import PurePosixPath
from typing import Any

from ..security import CommandPolicy
from ..state import RepositoryEntry
from .registry import ToolContext

_VERSION_MARKERS = ("rev", "revision", "version", "issued", "final", "draft", "superseded")
_DOC_NAMES = {"readme", "changelog", "changes", "revision", "transmittal", "version"}


def classify_file(path: str) -> str:
    name = PurePosixPath(path).name.lower()
    suffix = PurePosixPath(path).suffix.lower().lstrip(".")
    if any(marker in name for marker in _DOC_NAMES):
        return "version_document"
    return {
        "pdf": "pdf",
        "xlsx": "excel",
        "xlsm": "excel",
        "xls": "excel",
        "eml": "email",
        "ifc": "cad_ifc",
        "dxf": "cad_dxf",
        "dwg": "cad_dwg",
        "png": "image",
        "jpg": "image",
        "jpeg": "image",
        "csv": "table",
        "json": "structured",
        "yaml": "structured",
        "yml": "structured",
        "md": "document",
        "txt": "text",
    }.get(suffix, "other")


def version_signals(path: str) -> list[str]:
    lowered = path.lower()
    signals = [marker for marker in _VERSION_MARKERS if marker in lowered]
    if classify_file(path) == "version_document":
        signals.append("version_document")
    return signals


async def survey_repository(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    path = ctx.path_policy.normalize(str(args.get("path", ".")))
    max_depth = max(1, min(int(args.get("max_depth", 4)), 8))
    max_entries = max(1, min(int(args.get("max_entries", 1000)), 5000))
    command = (
        f"find {shlex.quote(path)} -maxdepth {max_depth} "
        "-printf '%y\\t%p\\t%s\\t%T@\\n' 2>/dev/null | "
        f"head -n {max_entries}"
    )
    CommandPolicy.check(command)
    result = await ctx.transport.request(
        {"type": "exec", "command": command, "timeout_sec": 60},
        timeout_sec=ctx.budget.clipped_timeout(60),
    )
    if result.get("exit_code") != 0:
        raise RuntimeError(f"Repository survey failed: {result.get('output', '')}")

    entries: list[RepositoryEntry] = []
    for line in str(result.get("output", "")).splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        entry_type, raw_path, raw_size, raw_mtime = parts[:4]
        try:
            size = int(raw_size)
            mtime = float(raw_mtime)
        except ValueError:
            continue
        normalized = ctx.path_policy.normalize(raw_path)
        entries.append(
            RepositoryEntry(
                path=normalized,
                kind="directory" if entry_type == "d" else classify_file(normalized),
                size=size,
                mtime=mtime,
                version_signals=version_signals(normalized),
            )
        )

    ctx.state.repository = {entry.path: entry for entry in entries}
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry.kind] = counts.get(entry.kind, 0) + 1
    version_candidates = [entry.path for entry in entries if entry.version_signals]
    listing = [f"{entry.kind}\t{entry.path}\t{entry.size} bytes" for entry in entries[:400]]
    summary = [
        f"Repository entries: {len(entries)}",
        f"Type counts: {counts}",
        f"Version clues: {len(version_candidates)}",
        *[f"version_signal: {path}" for path in version_candidates[:50]],
        "File listing (first 400):",
        *listing,
        *[f"... and {len(entries) - 400} more entries" if len(entries) > 400 else ""],
    ]
    return "\n".join(summary), {
        "entries": len(entries),
        "counts": counts,
        "version_candidates": len(version_candidates),
        "truncated": result.get("truncated", False),
    }


SURVEY_SCHEMA = {
    "type": "object",
    "properties": {
        "path": {"type": "string", "default": "."},
        "max_depth": {"type": "integer", "minimum": 1, "maximum": 8, "default": 4},
        "max_entries": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 1000},
    },
    "additionalProperties": False,
}
