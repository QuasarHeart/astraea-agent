"""Dispatch parsing by file type, isolating heavy parsing in a worker process."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import zipfile
from io import BytesIO
from typing import Any

from .base import ArtifactParser, suffix, summary
from .cad import DWGParser, DXFParser, IFCParser
from .email import EmailParser
from .excel import ExcelParser
from .image import ImageParser
from .models import ArtifactSummary
from .pdf import PDFParser
from .text import TextParser

_MAX_PARSE_BYTES = int(os.environ.get("ASTRAEA_MAX_PARSE_BYTES", 25 * 1024 * 1024))
_PARSE_TIMEOUT_SEC = float(os.environ.get("ASTRAEA_PARSE_TIMEOUT_SEC", 20))
_WORKER_MEMORY_BYTES = int(os.environ.get("ASTRAEA_PARSE_WORKER_MEMORY", 1536 * 1024 * 1024))
_TEXT_EXTENSIONS = {
    "txt",
    "md",
    "csv",
    "json",
    "yaml",
    "yml",
    "xml",
    "html",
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
        resource.setrlimit(resource.RLIMIT_CPU, (25, 25))
    except Exception:
        pass


def _parse_sync(path: str, data: bytes) -> ArtifactSummary:
    return ArtifactParsingService().parse(path, data)


def _worker_parse(path: str, data: bytes, connection: Any) -> None:
    _limit_worker_resources()
    try:
        connection.send(("ok", _parse_sync(path, data)))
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
            EmailParser(),
            IFCParser(),
            DXFParser(),
            DWGParser(),
            ImageParser(),
        ]
        self._by_extension = {
            extension: parser for parser in self.parsers for extension in parser.extensions
        }

    def _precheck(self, path: str, data: bytes) -> ArtifactSummary | None:
        if len(data) > _MAX_PARSE_BYTES:
            return summary(
                path,
                "unknown",
                "partial",
                data,
                warnings=[f"File exceeds parse limit {_MAX_PARSE_BYTES} bytes; skipped"],
            )
        if suffix(path) in {"xlsx", "xlsm"}:
            try:
                with zipfile.ZipFile(BytesIO(data)) as archive:
                    total = sum(item.file_size for item in archive.infolist())
                    compressed = max(1, len(data))
                    if total > 120 * 1024 * 1024 or total / compressed > 250:
                        return summary(
                            path,
                            "excel",
                            "partial",
                            data,
                            warnings=["Excel size/ratio exceeds safety limits; parsing skipped"],
                        )
            except zipfile.BadZipFile:
                return summary(
                    path, "excel", "failed", data, warnings=["Excel is not a valid ZIP container"]
                )
        return None

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        precheck = self._precheck(path, data)
        if precheck is not None:
            return precheck
        parser = self._by_extension.get(suffix(path))
        if parser is None:
            try:
                data.decode("utf-8")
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
            return parser.parse(path, data)
        except Exception as exc:
            return summary(
                path,
                parser.kind,
                "failed",
                data,
                warnings=[f"Parser exception: {type(exc).__name__}: {exc}"],
            )

    async def parse_async(self, path: str, data: bytes) -> ArtifactSummary:
        """Re-parsing runs in a separate process; timeouts/crashes cannot take down serve."""

        if suffix(path) in _TEXT_EXTENSIONS and len(data) <= 200_000:
            return self.parse(path, data)
        precheck = self._precheck(path, data)
        if precheck is not None:
            return precheck

        context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=False)
        process = context.Process(target=_worker_parse, args=(path, data, child), daemon=True)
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
