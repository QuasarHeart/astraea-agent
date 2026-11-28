"""Workspace file and command tools."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import shlex
import uuid
from pathlib import PurePosixPath
from typing import Any

from ..parsing import ArtifactParsingService
from ..security import CommandPolicy
from ..state.task import SOURCE_EXCERPT_LIMIT
from ..structured import StructuredOutputError
from .registry import CachedRead, ToolContext

_CHUNK_BYTES = 8 * 1024 * 1024
_PARSING = ArtifactParsingService()

_TEXT_LIKE = {
    "txt",
    "md",
    "csv",
    "json",
    "yaml",
    "yml",
    "xml",
    "html",
    "py",
    "ifc",
    "dxf",
    "sec",
    "idf",
    "ies",
    "ply",
    "cc",
    "hh",
    "h",
    "c",
    "hpp",
    "cpp",
    "step",
    "stp",
    "stf",
    "geojson",
    "svg",
    "kml",
    "tex",
    "sql",
    "sh",
    "js",
    "ts",
    "java",
    "go",
    "rs",
    "ruby",
    "dat",
    "asc",
    "rtf",
    "ics",
    "properties",
    "log",
    "ini",
    "cfg",
    "toml",
    "tsv",
    "rst",
}
_CONTAINER_PROBE_KINDS = {"pdf", "xlsx", "xlsm", "docx", "pptx", "eml", "zip", "fcstd"}


def _object_schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _suffix(path: str) -> str:
    return PurePosixPath(path).suffix.lower().lstrip(".")


def _number_lines(text: str, offset_line: int, max_lines: int | None) -> str:
    lines = text.splitlines()
    start = max(1, offset_line) - 1
    if start >= len(lines):
        return ""
    end = len(lines) if max_lines is None else min(len(lines), start + max(1, max_lines))
    return "\n".join(f"L{index + 1}: {lines[index]}" for index in range(start, end))


_CONTAINER_EXTRACT_SCRIPT = r"""
import hashlib, json, sys
path = {PATH!r}
pages = {PAGES!r}
sheet = {SHEET!r}
suffix = path.lower().rsplit(".", 1)[-1] if "." in path else ""
data = open(path, "rb").read()
digest = hashlib.sha256(data).hexdigest()
size = len(data)
text = ""
try:
    if suffix == "pdf":
        try:
            import fitz
            doc = fitz.open(path)
            total = len(doc)
            start, end = 1, total
            if pages:
                if "-" in pages:
                    a, b = pages.split("-", 1)
                    start = int(a) if a.strip() else 1
                    end = int(b) if b.strip() else total
                else:
                    start = end = int(pages)
            parts = []
            for i in range(max(0, start-1), min(total, end)):
                page = doc[i]
                parts.append(f"[page {i+1}]\n" + page.get_text())
                try:
                    for annot in page.annots() or []:
                        parts.append(f"[annotation page {i+1}] author={getattr(annot, 'info', {})}")
                except Exception:
                    pass
            text = "\n".join(parts)
            doc.close()
        except ImportError:
            from pypdf import PdfReader
            from io import BytesIO
            reader = PdfReader(BytesIO(data))
            total = len(reader.pages)
            start, end = 1, total
            if pages:
                if "-" in pages:
                    a, b = pages.split("-", 1)
                    start = int(a) if a.strip() else 1
                    end = int(b) if b.strip() else total
                else:
                    start = end = int(pages)
            parts = []
            for i in range(max(0, start-1), min(total, end)):
                try:
                    parts.append(f"[page {i+1}]\n" + (reader.pages[i].extract_text() or ""))
                except Exception as e:
                    parts.append(f"[page {i+1} failed: {e}]")
            text = "\n".join(parts)
    elif suffix in ("xlsx", "xlsm"):
        from openpyxl import load_workbook
        from io import BytesIO
        wb = load_workbook(BytesIO(data), data_only=False, read_only=True)
        cached = load_workbook(BytesIO(data), data_only=True, read_only=True)
        parts = []
        for ws in wb.worksheets:
            if sheet and ws.title != sheet:
                continue
            cws = cached[ws.title]
            lines = [f"[sheet {ws.title}]"]
            for row in ws.iter_rows(max_row=1000, max_col=80):
                for cell in row:
                    if cell.value is None:
                        continue
                    cv = cws.cell(cell.row, cell.column).value
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        lines.append(f"{cell.coordinate}={cv!r} [formula:{cell.value}]")
                    else:
                        lines.append(f"{cell.coordinate}={cell.value!r}")
            parts.append("\n".join(lines))
        wb.close(); cached.close()
        text = "\n".join(parts)
    elif suffix == "docx":
        import docx
        d = docx.Document(path)
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text for c in row.cells))
        text = "\n".join(parts)
    elif suffix == "pptx":
        from pptx import Presentation
        prs = Presentation(path)
        parts = []
        for i, slide in enumerate(prs.slides, 1):
            parts.append(f"[slide {i}]")
            for shape in slide.shapes:
                if shape.has_text_frame:
                    parts.append(shape.text)
                if shape.has_table:
                    for row in shape.table.rows:
                        parts.append(" | ".join(cell.text for cell in row.cells))
        text = "\n".join(parts)
    elif suffix == "eml":
        from email import policy
        from email.parser import BytesParser
        msg = BytesParser(policy=policy.default).parsebytes(data)
        parts = [
            f"From: {msg.get('From','')}",
            f"To: {msg.get('To','')}",
            f"Subject: {msg.get('Subject','')}",
        ]
        for part in msg.walk():
            if part.is_multipart():
                continue
            if part.get_content_type() == "text/plain":
                try:
                    parts.append(part.get_content())
                except Exception:
                    pass
        text = "\n".join(parts)
    elif suffix in ("zip", "fcstd"):
        import zipfile
        text_exts = (
            ".txt", ".md", ".json", ".xml", ".csv",
            ".htm", ".html", ".py", ".yaml", ".yml",
        )
        entries = []
        chunks = []
        total = 0
        with zipfile.ZipFile(path) as archive:
            for info in archive.infolist():
                name = info.filename
                if info.is_dir():
                    continue
                entries.append(f"{name} ({info.file_size} bytes)")
                low = name.lower()
                if not low.endswith(text_exts):
                    continue
                if total >= 400000:
                    continue
                try:
                    content = archive.read(info).decode("utf-8", errors="replace")
                except Exception:
                    continue
                chunks.append(f"===== {name} =====")
                chunks.append(content[:80000])
                total += len(content)
        header = f"[archive listing: {len(entries)} entries]"
        listed = "\n".join(entries[:500])
        text = header + "\n" + listed + "\n" + "\n".join(chunks)
except Exception as e:
    text = f"[container extraction failed: {type(e).__name__}: {e}]"
print(json.dumps({"text": text[:500000], "sha256": digest, "size": size},
                 ensure_ascii=False))
"""


async def _container_extract(
    path: str, pages: str | None, sheet: str | None, ctx: ToolContext
) -> tuple[str, dict[str, Any]] | None:
    script = (
        _CONTAINER_EXTRACT_SCRIPT.replace("{PATH!r}", repr(path))
        .replace("{PAGES!r}", repr(pages))
        .replace("{SHEET!r}", repr(sheet))
    )
    command = f"python3 <<'PYEOF'\n{script}\nPYEOF"
    try:
        result = await ctx.transport.request(
            {"type": "exec", "command": command, "timeout_sec": 120},
            timeout_sec=ctx.budget.clipped_timeout(120),
        )
    except Exception:
        return None
    output = str(result.get("output", "")).strip()
    if not output or output == "ok":
        return None
    line = output.splitlines()[-1] if output.splitlines() else output
    try:
        import json

        payload = json.loads(line)
    except Exception:
        start = line.find("{")
        if start < 0:
            return None
        try:
            payload = json.loads(line[start:])
        except Exception:
            return None
    if not isinstance(payload, dict) or not str(payload.get("text", "")).strip():
        return None
    if str(payload.get("text", "")).startswith("[container extraction failed"):
        return None
    return str(payload.get("text", "")), {
        "sha256": str(payload.get("sha256", "")),
        "size": int(payload.get("size", 0) or 0),
    }


def _read_cache_key(path: str, args: dict[str, Any]) -> str:
    max_bytes = max(1, min(int(args.get("max_bytes", 512 * 1024)), 10 * 1024 * 1024))
    max_lines_raw = args.get("max_lines")
    payload = {
        "path": path,
        "max_bytes": max_bytes,
        "offset_line": int(args.get("offset_line", 1) or 1),
        "max_lines": int(max_lines_raw) if max_lines_raw is not None else None,
        "pages": str(args.get("pages") or ""),
        "sheet": str(args.get("sheet") or ""),
        "raw": bool(args.get("raw", False)),
    }
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


async def read_file(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    path = ctx.path_policy.normalize(str(args["path"]))
    key = _read_cache_key(path, args)
    cached = ctx.read_cache.get(key)
    if cached is not None:
        metadata = cached.metadata
        metadata["cache_hit"] = True
        ctx.observer.audit_event("tool.read_cache_hit", path=path)
        return cached.content, metadata
    async with ctx.read_cache.lock_for(key):
        cached = ctx.read_cache.get(key)
        if cached is not None:
            metadata = cached.metadata
            metadata["cache_hit"] = True
            ctx.observer.audit_event("tool.read_cache_hit", path=path)
            return cached.content, metadata
        text, metadata = await _read_file_uncached(args, ctx)
        ctx.read_cache.put(key, CachedRead(path=path, content=text, metadata=metadata))
        return text, metadata


async def _read_file_uncached(
    args: dict[str, Any], ctx: ToolContext
) -> tuple[str, dict[str, Any]]:
    path = ctx.path_policy.normalize(str(args["path"]))
    max_bytes = max(1, min(int(args.get("max_bytes", 512 * 1024)), 10 * 1024 * 1024))
    offset_line = int(args.get("offset_line", 1) or 1)
    max_lines_raw = args.get("max_lines")
    max_lines = int(max_lines_raw) if max_lines_raw is not None else None
    pages = args.get("pages")
    sheet = args.get("sheet")
    raw_mode = bool(args.get("raw", False))
    suffix = _suffix(path)

    # Container-native extraction for office/PDF kinds (richest fidelity).
    if suffix in _CONTAINER_PROBE_KINDS and not raw_mode:
        probed = await _container_extract(
            path, str(pages) if pages else None, str(sheet) if sheet else None, ctx
        )
        if probed is not None:
            text, fingerprint = probed
            digest = fingerprint.get("sha256", "")
            size = fingerprint.get("size", len(text))
            if max_lines is not None or offset_line != 1:
                text = _number_lines(text, offset_line, max_lines)
            text = text[:max_bytes]
            evidence = ctx.state.add_evidence(
                "file",
                path,
                f"Read file {path} via container probe, size {size} bytes, SHA256 {digest}",
                metadata={
                    "path": path,
                    "size": size,
                    "sha256": digest,
                    "via": "container_probe",
                    "excerpt": text[:3000],
                },
            )
            evidence.sha256 = digest
            return text, {
                "path": path,
                "size": size,
                "sha256": digest,
                "artifact": {
                    "path": path,
                    "kind": suffix,
                    "status": "complete",
                    "size": size,
                    "sha256": digest,
                    "metadata": {"via": "container_probe"},
                    "chunk_count": 1,
                    "quantities": [],
                    "warnings": [],
                },
            }

    result = await ctx.transport.request(
        {"type": "read_file", "path": path},
        timeout_sec=ctx.budget.clipped_timeout(120),
    )
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error", "File read failed")))
    full_raw = base64.b64decode(result.get("content_b64", ""))
    digest = hashlib.sha256(full_raw).hexdigest()
    truncated_remote = bool(result.get("truncated"))
    remote_size = result.get("size")
    if suffix in _TEXT_LIKE or suffix == "":
        # Lossless line-paged text for every decodable kind (incl. CAD text).
        try:
            decoded = full_raw.decode("utf-8")
        except UnicodeDecodeError:
            decoded = full_raw.decode("utf-8", errors="replace")
        if raw_mode:
            was_clipped = len(decoded) > max_bytes
            text = decoded[:max_bytes]
        else:
            rendered_lines = _number_lines(decoded, offset_line, max_lines)
            was_clipped = len(rendered_lines.encode("utf-8")) > max_bytes
            text = rendered_lines[:max_bytes] if was_clipped else rendered_lines
            # Preserve quantities evidence for state tracking on small files.
        excerpt_complete = (
            offset_line == 1
            and max_lines is None
            and not truncated_remote
            and not was_clipped
            and len(text) <= SOURCE_EXCERPT_LIMIT
        )
        artifact_metadata: dict[str, Any]
        if len(full_raw) <= 200_000:
            artifact = await _PARSING.parse_async(path, full_raw)
            if truncated_remote:
                artifact.status = "partial"
                artifact.warnings.append(
                    "PLE read result truncated; SHA256 covers only the returned prefix"
                )
                artifact.metadata["truncated"] = True
                artifact.metadata["sha256_scope"] = "prefix"
                artifact.metadata["remote_size"] = remote_size
                artifact.size = int(remote_size or len(full_raw))
            artifact_metadata = artifact.tool_metadata()
        else:
            artifact_metadata = {
                "artifact": {
                    "path": path,
                    "kind": "text",
                    "status": "partial" if truncated_remote else "complete",
                    "size": int(remote_size or len(full_raw)),
                    "sha256": digest,
                    "metadata": {"truncated": truncated_remote},
                    "chunk_count": 1,
                    "quantities": [],
                    "warnings": ["Large text: quantities indexing skipped"],
                }
            }
        evidence = ctx.state.add_evidence(
            "file",
            path,
            f"Read file {path}, size {remote_size} bytes, SHA256 {digest}",
            metadata={
                "path": path,
                "size": remote_size,
                "sha256": digest,
                "artifact": artifact_metadata["artifact"],
                "excerpt": text[:SOURCE_EXCERPT_LIMIT],
                "excerpt_complete": excerpt_complete,
                "rendered_chars": len(text),
            },
        )
        evidence.sha256 = digest
        return text, {
            "path": path,
            "size": remote_size,
            "sha256": digest,
            **artifact_metadata,
        }

    artifact = await _PARSING.parse_async(path, full_raw)
    if truncated_remote:
        artifact.status = "partial"
        artifact.warnings.append(
            "PLE read result truncated; SHA256 covers only the returned prefix"
        )
        artifact.metadata["truncated"] = True
        artifact.metadata["sha256_scope"] = "prefix"
        artifact.metadata["remote_size"] = remote_size
        artifact.size = int(remote_size or len(full_raw))
    full_rendered = artifact.render_text(limit=max(max_bytes + 1, 200_000))
    if offset_line != 1 or max_lines is not None:
        # Paging over the rendered projection for binary kinds.
        paged = _number_lines(full_rendered, offset_line, max_lines)
        was_clipped = len(paged) > max_bytes
        text = paged[:max_bytes]
    else:
        was_clipped = len(full_rendered) > max_bytes
        text = full_rendered[:max_bytes]
    excerpt_complete = (
        offset_line == 1
        and max_lines is None
        and not truncated_remote
        and artifact.status == "complete"
        and not was_clipped
        and len(text) <= SOURCE_EXCERPT_LIMIT
    )
    artifact_metadata = artifact.tool_metadata()
    evidence = ctx.state.add_evidence(
        "file",
        path,
        f"Read file {path}, kind {artifact.kind}, status {artifact.status},"
        f"size {remote_size} bytes, SHA256 {digest}",
        metadata={
            "path": path,
            "size": remote_size,
            "sha256": digest,
            "artifact": artifact_metadata["artifact"],
            "excerpt": text[:SOURCE_EXCERPT_LIMIT],
            "excerpt_complete": excerpt_complete,
            "rendered_chars": len(text),
        },
    )
    evidence.sha256 = digest
    return text, {
        "path": path,
        "size": remote_size,
        "sha256": digest,
        **artifact_metadata,
    }


async def _atomic_write(path: str, data: bytes, ctx: ToolContext) -> dict[str, Any]:
    if len(data) > ctx.max_write_bytes:
        raise ValueError(f"Single write exceeds the task limit {ctx.max_write_bytes} bytes")
    chunk_bytes = min(_CHUNK_BYTES, ctx.max_write_bytes)
    temp_path = f"{path}.astraea-{uuid.uuid4().hex}.tmp"
    try:
        for offset in range(0, len(data), chunk_bytes):
            chunk = data[offset : offset + chunk_bytes]
            chunk_append = offset > 0
            result = await ctx.transport.request(
                {
                    "type": "write_file",
                    "path": temp_path,
                    "content_b64": base64.b64encode(chunk).decode("ascii"),
                    "append": chunk_append,
                },
                timeout_sec=ctx.budget.clipped_timeout(120),
            )
            if not result.get("ok"):
                raise RuntimeError(str(result.get("error", "File write failed")))
        if not data:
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
        # Invalidate before the first operation that can replace the target;
        # a transport exception may still mean the remote move succeeded.
        ctx.read_cache.invalidate(path)
        move = await ctx.transport.request(
            {"type": "exec", "command": move_command, "timeout_sec": 30},
            timeout_sec=ctx.budget.clipped_timeout(30),
        )
        if move.get("exit_code") != 0:
            raise RuntimeError(f"File replace failed: {move.get('output', '')}")
    except Exception:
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
    return await refresh_delivery_metadata(path, ctx)


async def write_file(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    path = ctx.path_policy.normalize(str(args["path"]))
    content = str(args["content"])
    data = content.encode("utf-8")
    if len(data) > ctx.max_write_bytes:
        raise ValueError(f"Single write exceeds the task limit {ctx.max_write_bytes} bytes")
    if bool(args.get("append", False)):
        # A later chunk may fail after earlier chunks already changed the file.
        ctx.read_cache.invalidate(path)
        chunk_bytes = min(_CHUNK_BYTES, ctx.max_write_bytes)
        for offset in range(0, len(data), chunk_bytes):
            chunk = data[offset : offset + chunk_bytes]
            result = await ctx.transport.request(
                {
                    "type": "write_file",
                    "path": path,
                    "content_b64": base64.b64encode(chunk).decode("ascii"),
                    "append": offset > 0 or bool(args.get("append")),
                },
                timeout_sec=ctx.budget.clipped_timeout(120),
            )
            if not result.get("ok"):
                raise RuntimeError(str(result.get("error", "File write failed")))
        metadata = await refresh_delivery_metadata(path, ctx)
    else:
        metadata = await _atomic_write(path, data, ctx)
    return f"Wrote {path}, size {metadata['size']} bytes", metadata


async def edit_file(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    path = ctx.path_policy.normalize(str(args["path"]))
    edits = args.get("edits")
    if not isinstance(edits, list) or not edits:
        raise ValueError("edits must be a non-empty list")
    result = await ctx.transport.request(
        {"type": "read_file", "path": path},
        timeout_sec=ctx.budget.clipped_timeout(120),
    )
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error", "File read failed")))
    if result.get("truncated"):
        raise ValueError(
            "Refusing to edit a file whose read was truncated; paged reads only return "
            "part of the content and rewriting it would lose data."
        )
    text = base64.b64decode(result.get("content_b64", "")).decode("utf-8", errors="replace")
    original = text
    for index, edit in enumerate(edits):
        if not isinstance(edit, dict):
            raise ValueError(f"edits[{index}] must be an object")
        old_text = str(edit.get("old_text", ""))
        new_text = str(edit.get("new_text", ""))
        if old_text == "":
            raise ValueError(f"edits[{index}]: old_text must not be empty")
        count = text.count(old_text)
        if count == 0:
            lines = text.splitlines()
            preview = "\n".join(lines[: min(20, len(lines))][:2000])
            raise ValueError(
                f"edits[{index}]: old_text not found in {path}. File starts with:\n{preview[:1000]}"
            )
        if count > 1 and edit.get("unique", True):
            raise ValueError(f"edits[{index}]: old_text matches {count} times; make it unique")
        text = text.replace(old_text, new_text, 1)
    if text == original:
        raise ValueError("edits produced no change")
    metadata = await _atomic_write(path, text.encode("utf-8"), ctx)
    return f"Edited {path}, {len(edits)} replacements", metadata


async def search_workspace(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    query = str(args.get("query", ""))
    if not query.strip():
        raise ValueError("query must not be empty")
    regex = bool(args.get("regex", False))
    include_docs = bool(args.get("include_docs", False))
    max_hits = max(1, min(int(args.get("max_hits", 80)), 500))
    try:
        re.compile(query) if regex else None
    except Exception as exc:
        raise ValueError(f"Invalid regex: {exc}") from exc
    base = ctx.path_policy.normalize(".")
    lines: list[str] = []
    # Text grep inside the container (fast, bounded).
    flag = "-E" if regex else "-F"
    escaped = shlex.quote(query)
    grep_cmd = (
        f"grep -R -n {flag} -I --binary-files=without-match -m 50 "
        f"--exclude-dir=.git --exclude-dir=__pycache__ --exclude-dir=node_modules "
        f"-- {escaped} {shlex.quote(base)} 2>/dev/null | head -n {max_hits}"
    )
    try:
        result = await ctx.transport.request(
            {"type": "exec", "command": grep_cmd, "timeout_sec": 60},
            timeout_sec=ctx.budget.clipped_timeout(60),
        )
        output = str(result.get("output", "")).strip()
        if output and output != "ok" and result.get("exit_code") in (0, 1):
            lines.extend(output.splitlines()[:max_hits])
    except Exception:
        pass
    if include_docs and len(lines) < max_hits:
        doc_script = r"""
import json, os, re
base = {BASE!r}
query = {QUERY!r}
regex = {REGEX!r}
max_hits = {MAXHITS!r}
hits = []
try:
    pat = re.compile(query) if regex else None
except Exception:
    pat = None
def matches(text):
    return bool(pat.search(text)) if pat else (query in text)
for root, dirs, files in os.walk(base, followlinks=True):
    dirs[:] = [d for d in dirs if d not in (".git", "__pycache__", "node_modules")]
    if len(hits) >= max_hits:
        break
    for fn in files:
        if len(hits) >= max_hits:
            break
        fp = os.path.join(root, fn)
        low = fn.lower()
        text = ""
        try:
            if low.endswith((".pdf",)):
                try:
                    import fitz
                    doc = fitz.open(fp)
                    for i, page in enumerate(doc):
                        t = page.get_text()
                        if matches(t):
                            hits.append(f"{fp}:page:{i+1}")
                            if len(hits) >= max_hits: break
                    doc.close()
                except ImportError:
                    pass
            elif low.endswith((".docx",)):
                import docx
                d = docx.Document(fp)
                full = "\n".join(p.text for p in d.paragraphs)
                if matches(full):
                    hits.append(f"{fp}:document")
            elif low.endswith((".xlsx", ".xlsm")):
                from openpyxl import load_workbook
                wb = load_workbook(fp, data_only=True, read_only=True)
                for ws in wb.worksheets:
                    for row in ws.iter_rows(max_row=500, max_col=60):
                        for cell in row:
                            if isinstance(cell.value, str) and matches(cell.value):
                                hits.append(f"{fp}:sheet:{ws.title}!{cell.coordinate}:{cell.value[:120]}")
                                if len(hits) >= max_hits: break
                        if len(hits) >= max_hits: break
                    if len(hits) >= max_hits: break
                wb.close()
            elif low.endswith((".eml",)):
                data = open(fp, "rb").read()
                if matches(data.decode("utf-8", errors="ignore")):
                    hits.append(f"{fp}:email")
        except Exception:
            continue
print(json.dumps(hits, ensure_ascii=False))
"""
        script = (
            doc_script.replace("{BASE!r}", repr(base))
            .replace("{QUERY!r}", repr(query))
            .replace("{REGEX!r}", repr(regex))
            .replace("{MAXHITS!r}", repr(max_hits))
        )
        try:
            doc_result = await ctx.transport.request(
                {
                    "type": "exec",
                    "command": f"python3 <<'PYEOF'\n{script}\nPYEOF",
                    "timeout_sec": 120,
                },
                timeout_sec=ctx.budget.clipped_timeout(120),
            )
            doc_out = str(doc_result.get("output", "")).strip()
            if doc_out and doc_out != "ok":
                doc_line = doc_out.splitlines()[-1]
                try:
                    doc_hits = json.loads(doc_line)
                except Exception:
                    doc_hits = []
                if isinstance(doc_hits, list):
                    lines.extend([str(h) for h in doc_hits][: max_hits - len(lines)])
        except Exception:
            pass
    # Local fallback for in-memory fixtures (tests / offline).
    if not lines:
        for item_path, item in ctx.state.repository.items():
            if item.kind in {"directory"}:
                continue
            if item_path not in ctx.transport.files if hasattr(ctx.transport, "files") else True:
                continue
        # No additional serve-side search; container is authoritative.
    body = "\n".join(lines[:max_hits]) if lines else f"No matches for {query!r} under {base}"
    return body, {"hits": len(lines), "query": query}


async def refresh_delivery_metadata(path: str, ctx: ToolContext) -> dict[str, Any]:
    """Re-read the full file to produce final fingerprints and parse metadata."""

    path = ctx.path_policy.normalize(path)
    ctx.read_cache.invalidate(path)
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
    if remote_size <= 1_000_000:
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
    else:
        # Large artifacts: fingerprint only, avoid a heavyweight parse.
        artifact = _PARSING.parse(path, b"")
        artifact.path = path
        artifact.status = "partial"
        artifact.size = remote_size
        artifact.sha256 = remote_hash
        artifact.warnings.append("Large file: fingerprint only, content parsing skipped")

    metadata = {
        "path": path,
        "size": remote_size,
        "sha256": remote_hash,
        **artifact.tool_metadata(),
    }
    existing = ctx.state.deliveries.get(path)
    graded = existing.graded if existing is not None else ctx.state.is_graded_delivery(path)
    ctx.state.mark_delivery(
        path,
        size=remote_size,
        sha256=remote_hash,
        metadata=metadata,
        graded=graded,
    )
    return metadata


def _truncate_head_tail(output: str, limit: int) -> str:
    if len(output) <= limit:
        return output
    if limit < 1000:
        return output[:limit] + "\n...[output truncated]"
    head_len = int(limit * 0.35)
    tail_len = limit - head_len - 64
    head = output[:head_len]
    tail = output[-tail_len:] if tail_len > 0 else ""
    notice = f"head {head_len} + tail {tail_len} of {len(output)}"
    return head + f"\n...[output truncated, showing {notice} chars]\n" + tail


async def run_command(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    command = str(args["command"])
    CommandPolicy.check(command, ctx.path_policy)
    workdir_raw = args.get("workdir")
    workdir: str | None = None
    if workdir_raw:
        workdir = ctx.path_policy.normalize(str(workdir_raw))
    timeout = min(
        int(args.get("timeout_sec", 120)),
        ctx.exec_timeout_sec,
        int(ctx.budget.clipped_timeout(600)),
    )
    exec_command = f"cd -- {shlex.quote(workdir)} && ({command})" if workdir else command
    # Commands may mutate any workspace path. Clear before execution because a
    # client timeout can hide a successful remote mutation.
    ctx.read_cache.invalidate()
    result = await ctx.transport.request(
        {"type": "exec", "command": exec_command, "timeout_sec": timeout},
        timeout_sec=ctx.budget.clipped_timeout(timeout + 5),
    )
    output = str(result.get("output", ""))
    if result.get("truncated"):
        output += "\n...[command output truncated by evaluator]"
    # Non-zero exits are normal engineering feedback, not host failures.
    exit_code = result.get("exit_code")
    if exit_code != 0 or result.get("timed_out"):
        header = f"[command exit_code={exit_code} timed_out={result.get('timed_out', False)}]\n"
        output = header + output
    output = _truncate_head_tail(output, ctx.settings.max_tool_output_chars)
    return output, {
        "exit_code": exit_code,
        "timed_out": result.get("timed_out", False),
        "truncated": result.get("truncated", False),
    }


def _state_update_from_operations(update: dict[str, Any]) -> dict[str, Any]:
    if "operations" not in update:
        # Direct callers may still use the legacy flat shape. The model-facing
        # schema exposes only typed operations.
        return update
    operations = update.get("operations")
    if not isinstance(operations, list):
        raise StructuredOutputError(
            "SEMANTIC_VALIDATION", "update.operations must be an array", "update.operations"
        )
    flat: dict[str, Any] = {}
    contract: dict[str, Any] = {}
    for operation in operations:
        if not isinstance(operation, dict):
            continue
        kind = str(operation.get("op", ""))
        data = {key: value for key, value in operation.items() if key != "op" and value is not None}
        if kind == "set_goal":
            flat["goal"] = data.get("goal")
        elif kind == "set_contract":
            contract.update(data)
        elif kind == "upsert_requirement":
            flat.setdefault("requirements", []).append(data)
        elif kind == "set_requirement_status":
            flat.setdefault("requirement_statuses", []).append(data)
        elif kind == "upsert_plan":
            flat.setdefault("plan", []).append(data)
        elif kind == "add_constraint":
            flat.setdefault("constraints", []).append(data)
        elif kind == "add_evidence":
            flat.setdefault("evidence", []).append(data)
        elif kind == "add_standard":
            flat.setdefault("standards", []).append(data)
        elif kind == "add_calculation":
            flat.setdefault("calculations", []).append(data)
        elif kind == "add_decision":
            flat.setdefault("decisions", []).append(data.get("text", ""))
        elif kind == "add_open_question":
            flat.setdefault("open_questions", []).append(data.get("text", ""))
        elif kind == "add_lesson":
            flat.setdefault("lessons", []).append(data)
        elif kind == "register_delivery":
            flat.setdefault("deliveries", []).append(data)
        else:
            raise StructuredOutputError(
                "SEMANTIC_VALIDATION",
                f"Unknown task-state operation: {kind or '<missing>'}",
                "update.operations",
            )
    if contract:
        flat["contract"] = contract
    return flat


async def update_task_state(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    update = args.get("update")
    if isinstance(update, str):
        # Some models double-encode the payload as a JSON string; accept it
        # when it parses to an object, then let normal validation proceed.
        try:
            update = json.loads(update)
        except json.JSONDecodeError as exc:
            raise StructuredOutputError(
                "INVALID_JSON",
                "update must be a JSON object, not a string; retry with the object inline",
                "update",
            ) from exc
    if not isinstance(update, dict):
        raise ValueError("update must be an object")
    payload_chars = len(json.dumps(update, ensure_ascii=False, separators=(",", ":")))
    if payload_chars > ctx.settings.max_state_payload_chars:
        raise StructuredOutputError(
            "PAYLOAD_TOO_LARGE",
            (
                f"State update is {payload_chars} chars; limit is "
                f"{ctx.settings.max_state_payload_chars}. Split it into smaller updates."
            ),
            "update",
        )
    state_update = _state_update_from_operations(update)
    report = ctx.state.apply_update(state_update)
    ctx.observer.audit_event(
        "task_state.updated",
        payload_chars=payload_chars,
        accepted_records=report.get("accepted_records", 0),
        applied_anything=bool(report.get("applied_anything")),
    )
    normalized = report.get("normalized", {})
    accepted = {
        key: counts.get("accepted", 0)
        for key, counts in normalized.items()
        if counts.get("accepted", 0)
    }
    ignored = {
        key: counts.get("ignored", 0)
        for key, counts in normalized.items()
        if counts.get("ignored", 0)
    }
    summary = ", ".join(f"{key}: {count} accepted" for key, count in accepted.items())
    content = "Task state updated"
    if summary:
        content += f" ({summary})"
    if ignored:
        content += "; ignored invalid/incomplete records: " + ", ".join(
            f"{key}={count}" for key, count in ignored.items()
        )
    if not report.get("applied_anything"):
        content = (
            "Task state unchanged: no recognized fields contained persistable data. "
            "Use typed update.operations such as upsert_requirement, upsert_plan, "
            "set_contract, add_open_question, or register_delivery."
        )
        if ignored:
            content += "; ignored invalid/incomplete records: " + ", ".join(
                f"{key}={count}" for key, count in ignored.items()
            )
    return content, {
        **report,
        "current_state": report.get("current_state", {}),
        "payload_chars": payload_chars,
    }


READ_SCHEMA = _object_schema(
    {
        "path": {"type": "string", "minLength": 1},
        "max_bytes": {"type": "integer", "minimum": 1, "maximum": 10_485_760, "default": 524_288},
        "offset_line": {"type": "integer", "minimum": 1, "default": 1},
        "max_lines": {"type": "integer", "minimum": 1, "maximum": 100000},
        "pages": {"type": "string"},
        "sheet": {"type": "string"},
        "raw": {"type": "boolean", "default": False},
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
EDIT_SCHEMA = _object_schema(
    {
        "path": {"type": "string", "minLength": 1},
        "edits": {
            "type": "array",
            "minItems": 1,
            "maxItems": 50,
            "items": {
                "type": "object",
                "properties": {
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                    "unique": {"type": "boolean", "default": True},
                },
                "required": ["old_text", "new_text"],
                "additionalProperties": False,
            },
        },
    },
    ["path", "edits"],
)
SEARCH_SCHEMA = _object_schema(
    {
        "query": {"type": "string", "minLength": 1},
        "regex": {"type": "boolean", "default": False},
        "include_docs": {"type": "boolean", "default": False},
        "max_hits": {"type": "integer", "minimum": 1, "maximum": 500, "default": 80},
    },
    ["query"],
)
COMMAND_SCHEMA = _object_schema(
    {
        "command": {"type": "string", "minLength": 1},
        "timeout_sec": {"type": "integer", "minimum": 1, "maximum": 600, "default": 120},
        "workdir": {"type": "string"},
    },
    ["command"],
)
def _state_operation(
    name: str, properties: dict[str, Any], required: tuple[str, ...] = ()
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {"op": {"const": name},
            **properties,
        },
        "required": ["op", *required],
        "additionalProperties": False,
    }


STATE_SCHEMA = _object_schema(
    {
        "update": {
            "type": "object",
            "description": (
                "Persist task state as a small list of typed operations. Each operation "
                "contains only the fields needed for that action. Do not include file "
                "contents or secrets."
            ),
            "properties": {
                "operations": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {
                        "oneOf": [
                            _state_operation(
                                "set_goal",
                                {"goal": {"type": "string", "minLength": 1}},
                                ("goal",),
                            ),
                            _state_operation(
                                "set_contract",
                                {
                                    "deliverables": {
                                        "type": "array",
                                        "items": {
                                            "oneOf": [
                                                {"type": "string", "minLength": 1},
                                                {
                                                    "type": "object",
                                                    "properties": {
                                                        "path": {"type": "string", "minLength": 1},
                                                        "description": {"type": "string"},
                                                    },
                                                    "required": ["path"],
                                                    "additionalProperties": False,
                                                },
                                            ]
                                        },
                                        "maxItems": 20,
                                    },
                                    "hard_constraints": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "maxItems": 20,
                                    },
                                    "soft_objectives": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "maxItems": 20,
                                    },
                                    "assumptions": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "maxItems": 20,
                                    },
                                    "acceptance_criteria": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "maxItems": 20,
                                    },
                                },
                            ),
                            _state_operation(
                                "upsert_requirement",
                                {
                                    "id": {"type": "string"},
                                    "statement": {"type": "string", "minLength": 1},
                                    "source": {"type": "string"},
                                    "acceptance": {"type": "string"},
                                    "hard": {"type": "boolean"},
                                },
                                ("statement",),
                            ),
                            _state_operation(
                                "set_requirement_status",
                                {
                                    "id": {"type": "string", "minLength": 1},
                                    "status": {
                                        "type": "string",
                                        "enum": ["unknown", "satisfied", "violated", "inferred"],
                                    },
                                    "evidence_ids": {
                                        "type": "array",
                                        "items": {"type": "string"},
                                        "maxItems": 20,
                                    },
                                    "note": {"type": "string"},
                                },
                                ("id", "status"),
                            ),
                            _state_operation(
                                "upsert_plan",
                                {
                                    "id": {"type": "string"},
                                    "title": {"type": "string", "minLength": 1},
                                    "verification": {"type": "string"},
                                    "status": {
                                        "type": "string",
                                        "enum": [
                                            "pending",
                                            "running",
                                            "done",
                                            "failed",
                                            "skipped",
                                        ],
                                    },
                                },
                                ("title",),
                            ),
                            _state_operation(
                                "add_constraint",
                                {"text": {"type": "string", "minLength": 1}},
                                ("text",),
                            ),
                            _state_operation(
                                "add_evidence",
                                {
                                    "source": {"type": "string"},
                                    "summary": {"type": "string"},
                                },
                                ("source", "summary"),
                            ),
                            _state_operation(
                                "add_standard",
                                {
                                    "code": {"type": "string"},
                                    "source": {"type": "string"},
                                    "clause": {"type": "string"},
                                },
                                ("code",),
                            ),
                            _state_operation(
                                "add_calculation",
                                {
                                    "title": {"type": "string"},
                                    "formula": {"type": "string"},
                                    "value": {"type": "number"},
                                    "unit": {"type": "string"},
                                    "dimension": {
                                        "type": "array",
                                        "items": {"type": "integer"},
                                        "minItems": 7,
                                        "maxItems": 7,
                                    },
                                },
                                ("formula", "value", "unit", "dimension"),
                            ),
                            _state_operation(
                                "add_decision",
                                {"text": {"type": "string", "minLength": 1}},
                                ("text",),
                            ),
                            _state_operation(
                                "add_open_question",
                                {"text": {"type": "string", "minLength": 1}},
                                ("text",),
                            ),
                            _state_operation(
                                "add_lesson",
                                {
                                    "trigger": {"type": "string"},
                                    "fix": {"type": "string", "minLength": 1},
                                    "validation": {"type": "string"},
                                },
                                ("fix",),
                            ),
                            _state_operation(
                                "register_delivery",
                                {
                                    "path": {"type": "string"},
                                    "note": {"type": "string"},
                                },
                                ("path",),
                            ),
                        ]
                    },
                }
            },
            "required": ["operations"],
            "additionalProperties": False,
        }
    },
    ["update"],
)
