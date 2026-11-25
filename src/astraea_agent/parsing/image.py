"""PNG/JPG image metadata and optional OCR."""

from __future__ import annotations

from io import BytesIO

from .base import ArtifactParser, summary
from .models import ArtifactSummary, EvidenceChunk


class ImageParser(ArtifactParser):
    kind = "image"
    extensions = ("png", "jpg", "jpeg", "tif", "tiff", "bmp")

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            from PIL import Image
        except ImportError:
            return summary(path, self.kind, "unsupported", data, warnings=["Missing Pillow"])
        try:
            image = Image.open(BytesIO(data))
            metadata = {
                "format": image.format,
                "mode": image.mode,
                "width": image.width,
                "height": image.height,
                "dpi": image.info.get("dpi"),
                "exif": {str(key): str(value) for key, value in image.getexif().items()},
            }
            chunks: list[EvidenceChunk] = []
            warnings: list[str] = []
            pixels = image.width * image.height
            if pixels > 20_000_000:
                warnings.append("Image exceeds 20M pixels; skipping OCR")
            else:
                try:
                    import pytesseract  # type: ignore[import-untyped]

                    ocr_image = image.copy()
                    ocr_image.thumbnail((2000, 2000))
                    text = pytesseract.image_to_string(ocr_image, timeout=10)
                    if text.strip():
                        chunks.append(
                            EvidenceChunk(
                                id=f"{path}:ocr",
                                text=text[:20000],
                                source_ref="image:ocr",
                                metadata={"method": "tesseract"},
                            )
                        )
                    else:
                        warnings.append("OCR recognized no text")
                except Exception as exc:
                    warnings.append(f"OCR unavailable: {type(exc).__name__}")
            return summary(
                path,
                self.kind,
                "partial" if warnings else "complete",
                data,
                metadata=metadata,
                chunks=chunks,
                warnings=warnings,
            )
        except Exception as exc:
            return summary(
                path, self.kind, "failed", data, warnings=[f"Image parsing failed: {exc}"]
            )
