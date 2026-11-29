"""PDF text and metadata parsing."""

from __future__ import annotations

import importlib
from io import BytesIO
from typing import Any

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
            try:
                pymupdf = importlib.import_module("pymupdf")
            except ImportError:
                pymupdf = None
            renderer = pymupdf.open(stream=data, filetype="pdf") if pymupdf else None
            chunks: list[EvidenceChunk] = []
            warnings: list[str] = []
            empty_pages = 0
            ocr_pages: list[int] = []
            annotation_count = 0
            for index, page in enumerate(reader.pages):
                try:
                    text = page.extract_text() or ""
                except Exception as exc:
                    warnings.append(f"Page {index + 1} extraction failed: {type(exc).__name__}")
                    continue
                metadata: dict[str, Any] = {"page": index + 1}
                if not text.strip() and renderer is not None:
                    try:
                        import pytesseract  # type: ignore[import-untyped]
                        from PIL import Image

                        pixmap = renderer[index].get_pixmap(dpi=200, alpha=False)
                        image = Image.open(BytesIO(pixmap.tobytes("png")))
                        text = pytesseract.image_to_string(image, timeout=30)
                        if text.strip():
                            ocr_pages.append(index + 1)
                            metadata["method"] = "ocr"
                    except Exception as exc:
                        warnings.append(
                            f"Page {index + 1} OCR failed: {type(exc).__name__}: {exc}"
                        )
                if not text.strip():
                    empty_pages += 1
                    continue
                chunks.append(
                    EvidenceChunk(
                        id=f"{path}:page:{index + 1}",
                        text=text,
                        source_ref=f"page:{index + 1}",
                        metadata=metadata,
                    )
                )
                for annot_ref in page.get("/Annots", []) or []:
                    try:
                        annot = annot_ref.get_object()
                        contents = str(annot.get("/Contents", ""))
                        title = str(annot.get("/T", ""))
                        subtype = str(annot.get("/Subtype", ""))
                        if contents or title:
                            annotation_count += 1
                            chunks.append(
                                EvidenceChunk(
                                    id=f"{path}:annotation:{index + 1}:{annotation_count}",
                                    text=f"subtype={subtype} title={title}\n{contents}",
                                    source_ref=f"annotation:page:{index + 1}",
                                    kind="metadata",
                                    metadata={"page": index + 1},
                                )
                            )
                    except Exception:
                        continue
            if renderer is not None:
                renderer.close()
            if empty_pages:
                warnings.append(f"{empty_pages} pages have no extractable text or OCR")
            metadata = {
                "pages": len(reader.pages),
                "encrypted": reader.is_encrypted,
                "ocr_pages": ocr_pages,
                "annotation_count": annotation_count,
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
