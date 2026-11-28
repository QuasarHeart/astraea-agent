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
        declared = {item.path for item in state.graded_deliveries()}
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
            if not item.graded:
                continue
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
            f"mkdir -p {shlex.quote(_SNAPSHOT_ROOT)} && cp -f --parents -- {quoted} "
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
        # Restore is best-effort: copy each vetted deliverable back to its exact
        # original path. Backup preserves the full absolute path under the
        # snapshot root via `cp --parents`, so same-basename files in different
        # directories do not collide.
        paths = [
            path
            for path, item in state.deliveries.items()
            if item.status not in {"missing", "invalid"}
        ]
        if not paths:
            return False
        quoted = " ".join(shlex.quote(path) for path in paths)
        restore_cmd = (
            f"for p in {quoted}; do "
            f's="{shlex.quote(_SNAPSHOT_ROOT)}${{p}}"; '
            'if [ -f "$s" ]; then mkdir -p "$(dirname -- "$p")"; cp -f "$s" "$p" 2>/dev/null; fi; '
            "done; echo done"
        )
        try:
            result = await ctx.transport.request(
                {"type": "exec", "command": restore_cmd, "timeout_sec": 30},
                timeout_sec=ctx.budget.clipped_timeout(30),
            )
        except Exception:
            return False
        return result.get("exit_code") == 0
