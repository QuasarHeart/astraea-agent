"""Deliverable change tracking and snapshot backup/rollback."""

from __future__ import annotations

import shlex
from typing import Any

_SNAPSHOT_ROOT = "/tmp/.astraea_snapshots/latest_good"


class DeliverableTracker:
    """Compare live files against the bootstrap baseline (best-effort)."""

    def __init__(self, observer: Any | None = None) -> None:
        self.observer = observer

    async def audit(self, state: Any, snapshot: Any, ctx: Any) -> dict[str, Any]:
        initial: dict[str, tuple[int, str]] = getattr(snapshot, "initial_hashes", {}) or {}
        declared = set(state.deliveries.keys())
        changed: list[str] = []
        missing: list[str] = []
        unchanged_empty: list[str] = []
        for path in sorted(declared | set(initial.keys())):
            item = state.deliveries.get(path)
            status = getattr(item, "status", None) if item is not None else None
            if status in {"missing", "invalid"}:
                missing.append(path)
                continue
            if path in initial:
                size, digest = initial[path]
                current_digest = getattr(item, "sha256", "") if item is not None else ""
                current_size = getattr(item, "size", None) if item is not None else None
                if current_digest and current_digest == digest:
                    unchanged_empty.append(path)
                elif path in declared or (current_size not in (None, size)):
                    changed.append(path)
            elif path in declared:
                changed.append(path)
        modified = [path for path in changed if path not in missing]
        return {
            "modified": modified,
            "missing": missing,
            "unchanged": unchanged_empty,
            "has_modified": bool(modified),
        }

    def empty_shells(self, state: Any, snapshot: Any) -> list[str]:
        initial: dict[str, tuple[int, str]] = getattr(snapshot, "initial_hashes", {}) or {}
        shells: list[str] = []
        for path, item in state.deliveries.items():
            if path in initial and item.sha256 and item.sha256 == initial[path][1]:
                shells.append(path)
        return shells


class DeliverableSnapshotManager:
    """Backup vetted deliverables and restore the last good set."""

    def __init__(self, observer: Any | None = None) -> None:
        self.observer = observer

    async def backup(self, state: Any, ctx: Any) -> bool:
        paths = [
            path
            for path, item in state.deliveries.items()
            if item.status not in {"missing", "invalid"}
        ]
        if not paths:
            return False
        quoted = " ".join(shlex.quote(path) for path in paths)
        command = (
            f"mkdir -p {shlex.quote(_SNAPSHOT_ROOT)} && cp -f {quoted} "
            f"{shlex.quote(_SNAPSHOT_ROOT)}/ 2>/dev/null; echo done"
        )
        try:
            result = await ctx.transport.request(
                {"type": "exec", "command": command, "timeout_sec": 30},
                timeout_sec=ctx.budget.clipped_timeout(30),
            )
        except Exception:
            return False
        return result.get("exit_code") == 0

    async def restore(self, state: Any, ctx: Any) -> bool:
        # Restore is best-effort: re-check the snapshot dir contents first.
        try:
            listing = await ctx.transport.request(
                {
                    "type": "exec",
                    "command": f"ls -1 {shlex.quote(_SNAPSHOT_ROOT)} 2>/dev/null",
                    "timeout_sec": 10,
                },
                timeout_sec=ctx.budget.clipped_timeout(10),
            )
        except Exception:
            return False
        names = [line for line in str(listing.get("output", "")).splitlines() if line.strip()]
        if not names:
            return False
        restore_cmd = (
            f"for f in {shlex.quote(_SNAPSHOT_ROOT)}/*; do "
            f'base=$(basename "$f"); find {shlex.quote(state.workdir)}'
            f' -name "$base" -type f | head -1 | xargs -r -I{{}} cp -f "$f" {{}}; done; echo done'
        )
        try:
            result = await ctx.transport.request(
                {"type": "exec", "command": restore_cmd, "timeout_sec": 30},
                timeout_sec=ctx.budget.clipped_timeout(30),
            )
        except Exception:
            return False
        return result.get("exit_code") == 0


def summarize_tracker(audit: dict[str, Any]) -> str:
    parts = [
        f"modified={len(audit.get('modified', []))}",
        f"missing={len(audit.get('missing', []))}",
        f"unchanged={len(audit.get('unchanged', []))}",
    ]
    if audit.get("missing"):
        parts.append("missing: " + ", ".join(audit["missing"][:5]))
    if audit.get("unchanged"):
        parts.append("unchanged shells: " + ", ".join(audit["unchanged"][:5]))
    return "; ".join(parts)


def extract_zip_entries(zip_bytes: bytes) -> list[str]:
    import zipfile
    from io import BytesIO

    try:
        with zipfile.ZipFile(BytesIO(zip_bytes)) as archive:
            return [info.filename for info in archive.infolist()][:10]
    except Exception:
        return []
