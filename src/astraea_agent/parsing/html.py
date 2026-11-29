"""HTML source, semantic static extraction, and optional dynamic rendering."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .base import ArtifactParser, summary
from .models import ArtifactSummary, EvidenceChunk


class _VisibleTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data: str) -> None:
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def _fallback_text(text: str) -> str:
    parser = _VisibleTextParser()
    parser.feed(text)
    return "\n".join(parser.parts)


def _static_html(text: str) -> tuple[dict[str, Any], str]:
    try:
        from bs4 import BeautifulSoup  # type: ignore[import-not-found]
    except ImportError:
        return {"renderer": "stdlib"}, _fallback_text(text)
    soup = BeautifulSoup(text, "html.parser")
    metadata: dict[str, Any] = {
        "renderer": "beautifulsoup",
        "title": soup.title.get_text(" ", strip=True) if soup.title else "",
        "links": [
            str(link.get("href")) for link in soup.find_all("a") if link.get("href")
        ],
        "forms": [
            {
                "action": str(form.get("action", "")),
                "method": str(form.get("method", "")),
                "fields": [str(field.get("name")) for field in form.find_all("input")],
            }
            for form in soup.find_all("form")
        ],
        "tables": [
            [
                [cell.get_text(" ", strip=True) for cell in row.find_all(["th", "td"])]
                for row in table.find_all("tr")
            ]
            for table in soup.find_all("table")
        ],
        "script_count": len(soup.find_all("script")),
    }
    for node in soup.find_all(["script", "style", "noscript"]):
        node.decompose()
    return metadata, soup.get_text("\n", strip=True)


def _playwright_render(text: str) -> tuple[str, str] | None:
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError:
        return None
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, timeout=10_000)
            try:
                context = browser.new_context(offline=True, java_script_enabled=True)
                page = context.new_page()
                page.set_content(text, wait_until="load", timeout=15_000)
                page.wait_for_timeout(500)
                return page.content(), page.locator("body").inner_text(timeout=5_000)
            finally:
                browser.close()
    except Exception:
        return None


def _system_browser_render(text: str) -> tuple[str, str] | None:
    browser_path = next(
        (
            path
            for name in (
                "chromium",
                "chromium-browser",
                "google-chrome",
                "google-chrome-stable",
            )
            if (path := shutil.which(name))
        ),
        None,
    )
    if browser_path is None:
        return None
    with tempfile.NamedTemporaryFile("w", suffix=".html", encoding="utf-8", delete=False) as handle:
        handle.write(text)
        temporary_path = Path(handle.name)
    try:
        result = subprocess.run(
            [
                browser_path,
                "--headless",
                "--disable-gpu",
                "--disable-background-networking",
                "--disable-extensions",
                "--no-sandbox",
                "--dump-dom",
                temporary_path.as_uri(),
            ],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if result.returncode != 0:
            return None
        dom = result.stdout
        _, visible = _static_html(dom)
        return dom, visible
    except (OSError, subprocess.TimeoutExpired):
        return None
    finally:
        temporary_path.unlink(missing_ok=True)


class HTMLFileParser(ArtifactParser):
    kind = "html"
    extensions = ("html", "htm")

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        from .text import decode_text

        try:
            text, encoding = decode_text(data)
        except UnicodeDecodeError as exc:
            return summary(path, self.kind, "failed", data, warnings=[str(exc)])
        metadata, visible = _static_html(text)
        metadata["encoding"] = encoding
        chunks = [
            EvidenceChunk(
                id=f"{path}:source",
                text=text,
                source_ref="html:source",
                metadata={"kind": "source"},
            ),
            EvidenceChunk(
                id=f"{path}:static-text",
                text=visible,
                source_ref="html:static-text",
                metadata={"kind": "static"},
            ),
        ]
        warnings: list[str] = []
        if int(metadata.get("script_count", 0)):
            rendered = _playwright_render(text) or _system_browser_render(text)
            if rendered is None:
                warnings.append(
                    "Dynamic HTML rendering unavailable; install Playwright Chromium "
                    "or a system Chromium binary"
                )
            else:
                dom, rendered_text = rendered
                metadata["dynamic_rendered"] = True
                chunks.extend(
                    [
                        EvidenceChunk(
                            id=f"{path}:rendered-dom",
                            text=dom,
                            source_ref="html:rendered-dom",
                            metadata={"kind": "rendered"},
                        ),
                        EvidenceChunk(
                            id=f"{path}:rendered-text",
                            text=rendered_text,
                            source_ref="html:rendered-text",
                            metadata={"kind": "rendered"},
                        ),
                    ]
                )
        return summary(
            path,
            self.kind,
            "partial" if warnings else "complete",
            data,
            metadata=metadata,
            chunks=chunks,
            warnings=warnings,
        )
