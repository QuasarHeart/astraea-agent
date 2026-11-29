"""EML header, body, and attachment parsing."""

from __future__ import annotations

from email import policy
from email.parser import BytesParser
from html.parser import HTMLParser
from typing import Any

from .base import ArtifactParser, chunk_text, summary
from .models import ArtifactSummary, EvidenceChunk


class _HTMLTextExtractor(HTMLParser):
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


def _html_to_text(value: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(value)
    return "\n".join(parser.parts)


class EmailParser(ArtifactParser):
    kind = "email"
    extensions = ("eml",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            message = BytesParser(policy=policy.default).parsebytes(data)
        except Exception as exc:
            return summary(
                path, self.kind, "failed", data, warnings=[f"Email parsing failed: {exc}"]
            )
        header_names = ("From", "To", "Cc", "Date", "Subject", "Message-ID")
        headers = {key: str(message.get(key, "")) for key in header_names}
        attachments: list[dict[str, Any]] = []
        body_parts: list[tuple[str, str]] = []
        warnings: list[str] = []
        chunks: list[EvidenceChunk] = []
        from .service import ArtifactParsingService

        service = ArtifactParsingService()
        for part_index, part in enumerate(message.walk()):
            if part.is_multipart():
                continue
            disposition = part.get_content_disposition()
            filename = part.get_filename()
            if disposition == "attachment" or filename:
                payload = part.get_payload(decode=True)
                raw = payload if isinstance(payload, bytes) else b""
                member_name = filename or f"attachment-{part_index}"
                parsed = service.parse(member_name, raw)
                attachments.append(
                    {
                        "filename": filename,
                        "content_type": part.get_content_type(),
                        "size": len(raw),
                        "kind": parsed.kind,
                        "status": parsed.status,
                        "warnings": parsed.warnings,
                    }
                )
                warnings.extend(f"{member_name}: {warning}" for warning in parsed.warnings)
                for chunk in parsed.chunks:
                    chunks.append(
                        EvidenceChunk(
                            id=f"{path}:{member_name}:{chunk.id}",
                            text=chunk.text,
                            source_ref=f"{member_name}:{chunk.source_ref}",
                            kind=chunk.kind,
                            metadata={**chunk.metadata, "attachment": member_name},
                        )
                    )
                continue
            if part.get_content_maintype() != "text":
                continue
            try:
                value = part.get_content()
            except Exception:
                payload = part.get_payload(decode=True)
                if not isinstance(payload, bytes):
                    continue
                from .text import decode_text

                try:
                    value, _ = decode_text(payload)
                except UnicodeDecodeError as exc:
                    warnings.append(f"body part {part_index}: {exc}")
                    continue
            if part.get_content_subtype() == "html":
                value = _html_to_text(value)
            body_parts.append((part.get_content_type(), value))
        chunks.insert(
            0,
            EvidenceChunk(
                id=f"{path}:headers",
                text="\n".join(f"{key}: {value}" for key, value in headers.items()),
                source_ref="headers",
                kind="metadata",
            ),
        )
        for index, (content_type, value) in enumerate(body_parts, 1):
            chunks.extend(
                EvidenceChunk(
                    id=f"{path}:body:{index}:{chunk_index}",
                    text=chunk.text,
                    source_ref=f"body:{index}:{content_type}:{chunk.source_ref}",
                    metadata={"content_type": content_type},
                )
                for chunk_index, chunk in enumerate(chunk_text(value, f"body:{index}"), 1)
            )
        return summary(
            path,
            self.kind,
            "partial" if warnings else "complete",
            data,
            metadata={
                "headers": headers,
                "all_headers": [(key, str(value)) for key, value in message.items()],
                "body_types": [content_type for content_type, _ in body_parts],
                "attachments": attachments,
            },
            chunks=chunks,
            warnings=warnings,
        )
