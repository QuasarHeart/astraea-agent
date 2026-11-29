"""Dispatch parsing by file type, isolating heavy parsing in a worker process."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import zipfile
from io import BytesIO
from typing import Any

from .archive import ArchiveParser
from .base import ArtifactParser, suffix, summary
from .cad import DWGParser, DXFParser, IFCParser
from .docx import DOCXParser
from .email import EmailParser
from .excel import ExcelParser
from .fcstd import FCStdParser
from .html import HTMLFileParser
from .image import ImageParser
from .models import ArtifactSummary
from .pdf import PDFParser
from .text import TextParser, decode_text

_PARSE_TIMEOUT_SEC = float(os.environ.get("ASTRAEA_PARSE_TIMEOUT_SEC", 120))
_WORKER_MEMORY_BYTES = int(os.environ.get("ASTRAEA_PARSE_WORKER_MEMORY", 1536 * 1024 * 1024))
_TEXT_EXTENSIONS = {
    "txt",
    "md",
    "csv",
    "json",
    "yaml",
    "yml",
    "xml",
    "py",
    "sec",
    "idf",
    "ies",
    "ply",
    "cc",
    "hh",
    "h",
    "c",
    "step",
    "stp",
}


def _limit_worker_resources() -> None:
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (_WORKER_MEMORY_BYTES, _WORKER_MEMORY_BYTES))
        resource.setrlimit(resource.RLIMIT_CPU, (110, 110))
    except Exception:
        pass


def _parse_sync(
    path: str, data: bytes, pages: str | None = None, sheet: str | None = None
) -> ArtifactSummary:
    return ArtifactParsingService().parse(path, data, pages=pages, sheet=sheet)


def _worker_parse(
    path: str,
    data: bytes,
    pages: str | None,
    sheet: str | None,
    connection: Any,
) -> None:
    _limit_worker_resources()
    try:
        connection.send(("ok", _parse_sync(path, data, pages, sheet)))
    except BaseException as exc:
        try:
            connection.send(("error", f"{type(exc).__name__}: {exc}"))
        except Exception:
            pass
    finally:
        connection.close()


class ArtifactParsingService:
    def __init__(self) -> None:
        self.parsers: list[ArtifactParser] = [
            TextParser(),
            PDFParser(),
            ExcelParser(),
            DOCXParser(),
            EmailParser(),
            HTMLFileParser(),
            ArchiveParser(),
            FCStdParser(),
            IFCParser(),
            DXFParser(),
            DWGParser(),
            ImageParser(),
        ]
        self._by_extension = {
            extension: parser for parser in self.parsers for extension in parser.extensions
        }

    def _precheck(self, path: str, data: bytes) -> ArtifactSummary | None:
        if suffix(path) == "xls":
            return summary(
                path,
                "excel",
                "unsupported",
                data,
                warnings=["Legacy .xls must be converted to .xlsx first"],
            )
        if suffix(path) in {"xlsx", "xlsm"}:
            try:
                with zipfile.ZipFile(BytesIO(data)):
                    pass
            except zipfile.BadZipFile:
                return summary(
                    path, "excel", "failed", data, warnings=["Excel is not a valid ZIP container"]
                )
        return None

    def parse(
        self,
        path: str,
        data: bytes,
        *,
        pages: str | None = None,
        sheet: str | None = None,
    ) -> ArtifactSummary:
        precheck = self._precheck(path, data)
        if precheck is not None:
            return precheck
        parser = self._by_extension.get(suffix(path))
        if parser is None:
            try:
                decode_text(data)
            except UnicodeDecodeError:
                return summary(
                    path,
                    "binary",
                    "unsupported",
                    data,
                    warnings=["Unknown binary type"],
                )
            parser = TextParser()
        try:
            artifact = parser.parse(path, data)
            return self._filter(artifact, pages=pages, sheet=sheet)
        except Exception as exc:
            return summary(
                path,
                parser.kind,
                "failed",
                data,
                warnings=[f"Parser exception: {type(exc).__name__}: {exc}"],
            )

    @staticmethod
    def _filter(
        artifact: ArtifactSummary,
        *,
        pages: str | None,
        sheet: str | None,
    ) -> ArtifactSummary:
        if pages and artifact.kind == "pdf":
            selected: set[int] = set()
            for item in pages.split(","):
                value = item.strip()
                if not value:
                    continue
                if "-" in value:
                    start, end = value.split("-", 1)
                    selected.update(
                        range(
                            int(start or 1),
                            int(end or artifact.metadata["pages"]) + 1,
                        )
                    )
                else:
                    selected.add(int(value))
            artifact.chunks = [
                chunk
                for chunk in artifact.chunks
                if int(chunk.metadata.get("page", 0)) in selected
            ]
            artifact.metadata["selected_pages"] = sorted(selected)
            if not artifact.chunks:
                artifact.status = "partial"
                artifact.warnings.append("No PDF chunks matched the requested pages")
        if sheet and artifact.kind == "excel":
            artifact.chunks = [
                chunk for chunk in artifact.chunks if chunk.metadata.get("sheet") == sheet
            ]
            artifact.metadata["selected_sheet"] = sheet
            if not artifact.chunks:
                artifact.status = "partial"
                artifact.warnings.append(f"No Excel chunks matched sheet {sheet!r}")
        return artifact

    async def parse_async(
        self,
        path: str,
        data: bytes,
        *,
        pages: str | None = None,
        sheet: str | None = None,
    ) -> ArtifactSummary:
        """Re-parsing runs in a separate process; timeouts/crashes cannot take down serve."""

        if suffix(path) in _TEXT_EXTENSIONS and len(data) <= 200_000:
            return self.parse(path, data, pages=pages, sheet=sheet)
        precheck = self._precheck(path, data)
        if precheck is not None:
            return precheck

        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        process = context.Process(
            target=_worker_parse,
            args=(path, data, pages, sheet, child),
            daemon=True,
        )
        process.start()
        child.close()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _PARSE_TIMEOUT_SEC
        try:
            while loop.time() < deadline:
                if parent.poll(0.05):
                    kind, payload = parent.recv()
                    if kind == "ok":
                        return payload
                    return summary(path, "unknown", "failed", data, warnings=[str(payload)])
                if not process.is_alive():
                    if parent.poll():
                        kind, payload = parent.recv()
                        if kind == "ok":
                            return payload
                        return summary(path, "unknown", "failed", data, warnings=[str(payload)])
                    return summary(
                        path,
                        "unknown",
                        "failed",
                        data,
                        warnings=[f"Parse worker exited abnormally: {process.exitcode}"],
                    )
                await asyncio.sleep(0.05)
            return summary(
                path,
                "unknown",
                "failed",
                data,
                warnings=[f"Parse timed out after {_PARSE_TIMEOUT_SEC:.0f}s; worker terminated"],
            )
        except (EOFError, OSError) as exc:
            return summary(
                path,
                "unknown",
                "failed",
                data,
                warnings=[f"Parse worker communication failed: {type(exc).__name__}"],
            )
        finally:
            if process.is_alive():
                process.terminate()
                process.join(timeout=1)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=1)
            parent.close()
