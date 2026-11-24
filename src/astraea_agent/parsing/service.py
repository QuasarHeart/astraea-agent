"""按文件类型分发解析，并将重解析隔离到工作进程。"""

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
_TEXT_EXTENSIONS = {"txt", "md", "csv", "json", "yaml", "yml", "xml", "html", "py"}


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
            extension: parser
            for parser in self.parsers
            for extension in parser.extensions
        }

    def _precheck(self, path: str, data: bytes) -> ArtifactSummary | None:
        if len(data) > _MAX_PARSE_BYTES:
            return summary(
                path,
                "unknown",
                "partial",
                data,
                warnings=[f"文件超过解析上限 {_MAX_PARSE_BYTES} bytes，未执行结构化解析"],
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
                            warnings=["Excel 解压体积或压缩比超过安全上限，未执行结构化解析"],
                        )
            except zipfile.BadZipFile:
                return summary(path, "excel", "failed", data, warnings=["Excel 不是合法 ZIP 容器"])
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
                    warnings=["未知二进制类型"],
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
                warnings=[f"解析器异常: {type(exc).__name__}: {exc}"],
            )

    async def parse_async(self, path: str, data: bytes) -> ArtifactSummary:
        """重解析在独立进程中执行，超时或崩溃不会拖垮 serve 进程。"""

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
                        warnings=[f"解析工作进程异常退出: {process.exitcode}"],
                    )
                await asyncio.sleep(0.05)
            return summary(
                path,
                "unknown",
                "failed",
                data,
                warnings=[f"解析超时 {_PARSE_TIMEOUT_SEC:.0f} 秒，工作进程已终止"],
            )
        except (EOFError, OSError) as exc:
            return summary(
                path,
                "unknown",
                "failed",
                data,
                warnings=[f"解析工作进程通信失败: {type(exc).__name__}"],
            )
        finally:
            if process.is_alive():
                process.terminate()
                process.join(timeout=1)
                if process.is_alive():
                    process.kill()
                    process.join(timeout=1)
            parent.close()
