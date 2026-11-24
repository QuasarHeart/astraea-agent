"""按文件类型分发解析器。"""

from __future__ import annotations

from .base import ArtifactParser, suffix, summary
from .cad import DWGParser, DXFParser, IFCParser
from .email import EmailParser
from .excel import ExcelParser
from .image import ImageParser
from .models import ArtifactSummary
from .pdf import PDFParser
from .text import TextParser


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

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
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
