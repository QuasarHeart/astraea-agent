"""Multimodal viewport rendering for drawings and PDF pages."""

from __future__ import annotations

import base64
import hashlib
import shlex
import uuid
from pathlib import PurePosixPath
from typing import Any

from .registry import ToolContext


def _schema(properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


_RENDER_SCRIPT = r"""
import json, sys
path = {PATH!r}
page = {PAGE!r}
crop = {CROP!r}
dpi = {DPI!r}
grid = {GRID!r}
out = {OUT!r}
suffix = path.lower().rsplit(".", 1)[-1] if "." in path else ""
from PIL import Image, ImageDraw
img = None
if suffix == "pdf":
    try:
        import fitz
        doc = fitz.open(path)
        idx = max(0, (page or 1) - 1)
        if idx >= len(doc):
            raise ValueError("page out of range")
        pix = doc[idx].get_pixmap(dpi=dpi)
        import io
        img = Image.frombytes("RGB", [pix.w, pix.h], pix.samples)
        doc.close()
    except ImportError:
        import subprocess, tempfile, os
        with tempfile.TemporaryDirectory() as tmp:
            cmd = ["pdftoppm", "-png", "-r", str(dpi), "-f", str(page or 1), "-singlefile", path]
            subprocess.run(cmd + [os.path.join(tmp, "p")], check=True, capture_output=True)
            img = Image.open(os.path.join(tmp, "p.png")).convert("RGB")
elif suffix in ("png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff"):
    img = Image.open(path).convert("RGB")
else:
    raise ValueError("unsupported view kind: " + suffix)
w, h = img.size
if crop is not None:
    x0 = max(0.0, min(1.0, float(crop[0]))); y0 = max(0.0, min(1.0, float(crop[1])))
    x1 = max(0.0, min(1.0, float(crop[2]))); y1 = max(0.0, min(1.0, float(crop[3])))
    img = img.crop((int(x0*w), int(y0*h), int(x1*w), int(y1*h)))
    w, h = img.size
if grid:
    draw = ImageDraw.Draw(img)
    for i in range(11):
        x = int(i/10*(w-1))
        draw.line([(x, 0), (x, h)], fill=(255, 0, 0), width=1)
        draw.text((x+2, 2), f"{i/10:.1f}", fill=(255, 0, 0))
    for j in range(11):
        y = int(j/10*(h-1))
        draw.line([(0, y), (w, y)], fill=(255, 0, 0), width=1)
        draw.text((2, y+2), f"{j/10:.1f}", fill=(255, 0, 0))
# Bound long edge to 2048 for token budget.
long_edge = max(w, h)
if long_edge > 2048:
    scale = 2048 / long_edge
    img = img.resize((int(w*scale), int(h*scale)))
img.save(out, "PNG")
print(json.dumps({
    "width": img.size[0], "height": img.size[1],
    "source_width": w, "source_height": h,
}, ensure_ascii=False))
"""


async def view_image(args: dict[str, Any], ctx: ToolContext) -> tuple[str, dict[str, Any]]:
    path = ctx.path_policy.normalize(str(args["path"]))
    page = args.get("page")
    crop = args.get("crop")
    dpi = int(args.get("dpi", 200))
    grid = bool(args.get("grid", False))
    if crop is not None:
        if not isinstance(crop, list) or len(crop) != 4:
            raise ValueError("crop must be [x0, y0, x1, y1]")
        crop = [float(v) for v in crop]
        if not (0 <= crop[0] < crop[2] <= 1 and 0 <= crop[1] < crop[3] <= 1):
            raise ValueError("crop must be normalized [0,1] with x0<x1, y0<y1")
    suffix = PurePosixPath(path).suffix.lower().lstrip(".")
    if suffix not in {"png", "jpg", "jpeg", "webp", "bmp", "tif", "tiff", "pdf"}:
        raise ValueError(f"view_image supports images and PDFs, got .{suffix}")
    out_path = f"/tmp/astraea-view-{uuid.uuid4().hex}.png"
    script = (
        _RENDER_SCRIPT.replace("{PATH!r}", repr(path))
        .replace("{PAGE!r}", repr(page))
        .replace("{CROP!r}", repr(crop))
        .replace("{DPI!r}", repr(dpi))
        .replace("{GRID!r}", repr(grid))
        .replace("{OUT!r}", repr(out_path))
    )
    command = f"python3 <<'PYEOF'\n{script}\nPYEOF"
    result = await ctx.transport.request(
        {"type": "exec", "command": command, "timeout_sec": 120},
        timeout_sec=ctx.budget.clipped_timeout(120),
    )
    if result.get("exit_code") != 0:
        raise RuntimeError(f"view_image render failed: {str(result.get('output', ''))[:2000]}")
    # The offline fixture returns a generic ok without creating the file.
    read_result = await ctx.transport.request(
        {"type": "read_file", "path": out_path},
        timeout_sec=ctx.budget.clipped_timeout(120),
    )
    if not read_result.get("ok"):
        _ = shlex.quote(out_path)
        raise RuntimeError("view_image rendered but PNG was not readable via transport")
    raw = base64.b64decode(read_result.get("content_b64", ""))
    digest = hashlib.sha256(raw).hexdigest()
    try:
        await ctx.transport.request(
            {"type": "exec", "command": f"rm -f -- {shlex.quote(out_path)}", "timeout_sec": 10},
            timeout_sec=ctx.budget.clipped_timeout(10),
        )
    except Exception:
        pass
    text = (
        f"Visual attachment from view_image: {path}"
        + (f" page={page}" if page else "")
        + (f" crop={crop}" if crop else "")
        + f" dpi={dpi} grid={grid} png_bytes={len(raw)} sha256={digest}"
    )
    return text, {
        "path": path,
        "image_b64": base64.b64encode(raw).decode("ascii"),
        "image_mime": "image/png",
        "image_sha256": digest,
        "image_bytes": len(raw),
        "page": page,
        "crop": crop,
        "dpi": dpi,
        "grid": grid,
    }


VIEW_SCHEMA = _schema(
    {
        "path": {"type": "string", "minLength": 1},
        "page": {"type": "integer", "minimum": 1},
        "crop": {
            "type": "array",
            "items": {"type": "number", "minimum": 0, "maximum": 1},
            "minItems": 4,
            "maxItems": 4,
        },
        "dpi": {"type": "integer", "minimum": 72, "maximum": 600, "default": 200},
        "grid": {"type": "boolean", "default": False},
    },
    ["path"],
)
