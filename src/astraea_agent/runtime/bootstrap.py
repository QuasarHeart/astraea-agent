"""Zero-turn workspace bootstrap probe."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..contracts import TaskEnvelope

_PROBE_SCRIPT = r"""
import hashlib, importlib.util, json, os, shutil, sys
workdir = {WORKDIR!r}
candidates = [
    "/filesystem", "/workspace", "/app/files", "/app/output",
    "/.apps_data", "/app", "/tmp", workdir,
]
aliases = []
for c in candidates:
    if os.path.exists(c):
        try:
            aliases.append({"alias": c, "real": os.path.realpath(c), "isdir": os.path.isdir(c)})
        except Exception:
            pass
real_workdir = os.path.realpath(workdir) if os.path.exists(workdir) else workdir
tree = []
hashes = {}
count = 0
for root, dirs, files in os.walk(workdir, followlinks=True):
    skip = (".git", "__pycache__", "node_modules", ".astraea_snapshots")
    dirs[:] = [d for d in dirs if d not in skip]
    depth = root[len(workdir):].count(os.sep)
    if depth > 6:
        dirs[:] = []
        continue
    for fn in sorted(files):
        if count >= 2000:
            break
        fp = os.path.join(root, fn)
        try:
            size = os.path.getsize(fp)
        except OSError:
            continue
        tree.append(f"{fp}\t{size}")
        count += 1
        # Baseline hashes for output-like paths (bounded cost).
        low = fp.lower()
        exts = (".zip", ".ifc", ".xlsx", ".docx", ".pdf", ".csv", ".json", ".dxf", ".md", ".py")
        if len(hashes) < 300 and ("/output/" in fp or "/submission" in fp or low.endswith(exts)):
            if size <= 20*1024*1024 and size >= 0:
                try:
                    h = hashlib.sha256()
                    with open(fp, "rb") as fh:
                        for chunk in iter(lambda: fh.read(1024*1024), b""):
                            h.update(chunk)
                    hashes[fp] = [size, h.hexdigest()]
                except OSError:
                    pass
packages = [
    "numpy", "scipy", "pandas", "openpyxl", "docx", "fitz", "pdfplumber",
    "reportlab", "ezdxf", "ifcopenshell", "pptx", "formulas", "PIL",
]
found_packages = [p for p in packages if importlib.util.find_spec(p) is not None]
binaries = [
    "python3", "libreoffice", "pdftoppm", "pdftotext", "tesseract",
    "jq", "zip", "unzip", "freecadcmd", "grep", "find",
]
found_bins = [b for b in binaries if shutil.which(b) is not None]
print(json.dumps({
    "workdir": workdir, "real_workdir": real_workdir, "aliases": aliases,
    "tree": tree[:2000], "hashes": hashes,
    "packages": found_packages, "binaries": found_bins,
}, ensure_ascii=False))
"""


@dataclass(slots=True)
class WorkspaceSnapshot:
    workdir: str
    real_workdir: str
    mount_aliases: dict[str, str] = field(default_factory=dict)
    writable_roots: list[str] = field(default_factory=list)
    tree_lines: list[str] = field(default_factory=list)
    initial_hashes: dict[str, tuple[int, str]] = field(default_factory=dict)
    python_packages: list[str] = field(default_factory=list)
    cli_binaries: list[str] = field(default_factory=list)
    mcp_catalog_summary: str = ""

    def render_workspace_map(self) -> str:
        alias_text = (
            ", ".join(f"{alias} -> {real}" for alias, real in sorted(self.mount_aliases.items()))
            or self.workdir
        )
        tree_text = "\n".join(self.tree_lines[:300])
        if len(self.tree_lines) > 300:
            tree_text += f"\n... and {len(self.tree_lines) - 300} more files (page via tools)"
        hash_text = (
            "\n".join(
                f"{path} size={size} sha256={digest}"
                for path, (size, digest) in sorted(self.initial_hashes.items())[:50]
            )
            or "(no baseline artifacts captured)"
        )
        return (
            f"[Turn-0 workspace map]\n"
            f"Workdir: {self.workdir} (real: {self.real_workdir})\n"
            f"Mount aliases: {alias_text}\n"
            f"Writable roots: {', '.join(self.writable_roots) or self.workdir}\n"
            f"Python packages available: {', '.join(self.python_packages) or 'unknown'}\n"
            f"CLI binaries available: {', '.join(self.cli_binaries) or 'unknown'}\n"
            f"{self.mcp_catalog_summary}\n"
            f"File tree (first 300):\n{tree_text}\n"
            f"Baseline artifact hashes:\n{hash_text}\n"
            "Use read_file (offset/max_lines/pages), view_image (crop/grid), "
            "search_workspace, edit_file and run_command for lossless access."
        )

    def render_turn0(self, instruction: str) -> str:
        return f"{instruction}\n\n{self.render_workspace_map()}"


class BootstrapProbe:
    """One-shot container probe; never consumes a model call."""

    def __init__(self, observer: Any | None = None) -> None:
        self.observer = observer

    async def run(self, envelope: TaskEnvelope, ctx: Any) -> WorkspaceSnapshot:
        script = _PROBE_SCRIPT.replace("{WORKDIR!r}", repr(envelope.workdir))
        command = f"python3 <<'PYEOF'\n{script}\nPYEOF"
        snapshot = WorkspaceSnapshot(workdir=envelope.workdir, real_workdir=envelope.workdir)
        try:
            result = await ctx.transport.request(
                {"type": "exec", "command": command, "timeout_sec": 60},
                timeout_sec=ctx.budget.clipped_timeout(60),
            )
        except Exception as exc:
            if self.observer is not None:
                self.observer.audit_event("bootstrap.failed", error=type(exc).__name__)
            return snapshot
        output = str(result.get("output", "")).strip()
        if not output or output == "ok":
            return snapshot
        line = output.splitlines()[-1] if output.splitlines() else output
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            start = line.find("{")
            if start < 0:
                return snapshot
            try:
                payload = json.loads(line[start:])
            except json.JSONDecodeError:
                return snapshot
        if not isinstance(payload, dict):
            return snapshot
        snapshot.real_workdir = str(payload.get("real_workdir", envelope.workdir))
        for item in payload.get("aliases", []) or []:
            if isinstance(item, dict) and item.get("alias"):
                snapshot.mount_aliases[str(item["alias"])] = str(item.get("real", item["alias"]))
        snapshot.writable_roots = sorted(snapshot.mount_aliases.keys()) or [envelope.workdir]
        snapshot.tree_lines = [str(line) for line in (payload.get("tree", []) or [])]
        raw_hashes = payload.get("hashes", {}) or {}
        for path, pair in raw_hashes.items():
            if isinstance(pair, list) and len(pair) == 2:
                try:
                    snapshot.initial_hashes[str(path)] = (int(pair[0]), str(pair[1]))
                except (TypeError, ValueError):
                    continue
        snapshot.python_packages = [str(p) for p in (payload.get("packages", []) or [])]
        snapshot.cli_binaries = [str(b) for b in (payload.get("binaries", []) or [])]
        return snapshot
