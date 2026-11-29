"""DOCX body, header/footer, text-box, comment, and embedded-file parsing."""

from __future__ import annotations

import zipfile
from io import BytesIO
from typing import Any
from xml.etree import ElementTree

from .base import ArtifactParser, summary
from .models import ArtifactSummary, EvidenceChunk


def _container_text(container: Any) -> str:
    parts = [paragraph.text for paragraph in container.paragraphs]
    for table in container.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text for cell in row.cells))
    return "\n".join(parts)


def _xml_text(raw: bytes) -> str:
    root = ElementTree.fromstring(raw)
    values: list[str] = []
    for node in root.iter():
        local = node.tag.rsplit("}", 1)[-1]
        if local in {"t", "delText", "instrText"} and node.text:
            values.append(node.text)
    return "\n".join(values)


def _textbox_text(raw: bytes) -> str:
    root = ElementTree.fromstring(raw)
    values: list[str] = []
    for node in root.iter():
        if node.tag.rsplit("}", 1)[-1] != "txbxContent":
            continue
        for child in node.iter():
            if child.tag.rsplit("}", 1)[-1] in {"t", "delText"} and child.text:
                values.append(child.text)
    return "\n".join(values)


class DOCXParser(ArtifactParser):
    kind = "docx"
    extensions = ("docx",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            import docx  # type: ignore[import-not-found]
        except ImportError:
            return summary(
                path,
                self.kind,
                "unsupported",
                data,
                warnings=["python-docx is required to read DOCX files"],
            )
        try:
            document = docx.Document(BytesIO(data))
            archive = zipfile.ZipFile(BytesIO(data))
        except Exception as exc:
            return summary(
                path,
                self.kind,
                "failed",
                data,
                warnings=[f"DOCX parsing failed: {type(exc).__name__}: {exc}"],
            )

        chunks: list[EvidenceChunk] = []
        warnings: list[str] = []
        embedded: list[dict[str, object]] = []
        xml_parts: list[dict[str, str]] = []
        with archive:
            for name in archive.namelist():
                if not name.startswith("word/") or not name.endswith(".xml"):
                    continue
                try:
                    raw = archive.read(name)
                except Exception as exc:
                    warnings.append(f"{name}: {type(exc).__name__}: {exc}")
                    continue
                if name == "word/document.xml":
                    text = _textbox_text(raw)
                    if text:
                        xml_parts.append({"part": name, "kind": "textboxes", "text": text})
                elif name.startswith(("word/header", "word/footer")):
                    text = _textbox_text(raw)
                    if text:
                        xml_parts.append({"part": name, "kind": "textboxes", "text": text})
                elif name in {
                    "word/comments.xml",
                    "word/footnotes.xml",
                    "word/endnotes.xml",
                }:
                    text = _xml_text(raw)
                    if text:
                        xml_parts.append({"part": name, "kind": "annotations", "text": text})
            for info in archive.infolist():
                if not info.filename.startswith("word/embeddings/") or info.is_dir():
                    continue
                raw = archive.read(info)
                from .service import ArtifactParsingService

                parsed = ArtifactParsingService().parse(info.filename, raw)
                embedded.append(
                    {
                        "name": info.filename,
                        "size": len(raw),
                        "kind": parsed.kind,
                        "status": parsed.status,
                        "warnings": parsed.warnings,
                    }
                )
                warnings.extend(f"{info.filename}: {warning}" for warning in parsed.warnings)
                for chunk in parsed.chunks:
                    chunks.append(
                        EvidenceChunk(
                            id=f"{path}:{info.filename}:{chunk.id}",
                            text=chunk.text,
                            source_ref=f"{info.filename}:{chunk.source_ref}",
                            kind=chunk.kind,
                            metadata={**chunk.metadata, "member": info.filename},
                        )
                    )

        sections = [
            (
                "body",
                _container_text(document),
            )
        ]
        seen_parts: set[str] = set()
        for index, section in enumerate(document.sections, 1):
            for label, container in (
                ("header", section.header),
                ("first_header", section.first_page_header),
                ("even_header", section.even_page_header),
                ("footer", section.footer),
                ("first_footer", section.first_page_footer),
                ("even_footer", section.even_page_footer),
            ):
                part_name = str(getattr(container.part, "partname", ""))
                if part_name and part_name in seen_parts:
                    continue
                if part_name:
                    seen_parts.add(part_name)
                text = _container_text(container)
                if text:
                    sections.append((f"section{index}:{label}", text))
        for label, text in sections:
            chunks.extend(
                EvidenceChunk(
                    id=f"{path}:{label}:{index}",
                    text=part,
                    source_ref=f"{label}:chars:{offset}-{offset + len(part)}",
                    metadata={"part": label},
                )
                for index, (offset, part) in enumerate(
                    (offset, text[offset : offset + 4000]) for offset in range(0, len(text), 4000)
                )
            )
        for part in xml_parts:
            chunks.extend(
                EvidenceChunk(
                    id=f"{path}:{part['part']}:{index}",
                    text=value,
                    source_ref=(
                        f"{part['part']}:{part['kind']}:chars:{offset}-{offset + len(value)}"
                    ),
                    kind="metadata",
                    metadata={"part": part["part"], "kind": part["kind"]},
                )
                for index, (offset, value) in enumerate(
                    (offset, part["text"][offset : offset + 4000])
                    for offset in range(0, len(part["text"]), 4000)
                )
            )
        return summary(
            path,
            self.kind,
            "partial" if warnings else "complete",
            data,
            metadata={
                "paragraphs": len(document.paragraphs),
                "tables": len(document.tables),
                "sections": len(document.sections),
                "inline_shapes": len(document.inline_shapes),
                "xml_parts": xml_parts,
                "embedded": embedded,
            },
            chunks=chunks,
            warnings=warnings,
        )
