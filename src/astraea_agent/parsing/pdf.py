"""PDF text and metadata parsing."""

from __future__ import annotations

from io import BytesIO

from .base import ArtifactParser, summary
from .models import ArtifactSummary, EvidenceChunk, ParseStatus


class PDFParser(ArtifactParser):
    kind = "pdf"
    extensions = ("pdf",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            from pypdf import PdfReader
        except ImportError:
            return summary(path, self.kind, "unsupported", data, warnings=["Missing pypdf"])
        try:
            reader = PdfReader(BytesIO(data))
            if reader.is_encrypted:
                return summary(path, self.kind, "failed", data, warnings=["PDF is encrypted"])
            chunks: list[EvidenceChunk] = []
            warnings: list[str] = []
            empty_pages = 0
            for index, page in enumerate(reader.pages[:200]):
                try:
                    text = page.extract_text() or ""
                except Exception as exc:
                    warnings.append(f"Page {index + 1} extraction failed: {type(exc).__name__}")
                    continue
                if not text.strip():
                    empty_pages += 1
                    continue
                chunks.append(
                    EvidenceChunk(
                        id=f"{path}:page:{index + 1}",
                        text=text[:12000],
                        source_ref=f"page:{index + 1}",
                        metadata={"page": index + 1},
                    )
                )
            if empty_pages:
                warnings.append(f"{empty_pages} pages have no text; likely scans")
            if len(reader.pages) > 200:
                warnings.append("PDF exceeds 200 pages; parsing only the first 200")
            metadata = {
                "pages": len(reader.pages),
                "encrypted": reader.is_encrypted,
                "document_info": {
                    key: str(value) for key, value in (reader.metadata or {}).items()
                },
            }
            status: ParseStatus = "complete" if chunks and not warnings else "partial"
            return summary(
                path,
                self.kind,
                status,
                data,
                metadata=metadata,
                chunks=chunks,
                warnings=warnings,
            )
        except Exception as exc:
            return summary(path, self.kind, "failed", data, warnings=[f"PDF parsing failed: {exc}"])
