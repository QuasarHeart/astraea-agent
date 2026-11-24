"""EML 邮件头、正文与附件解析。"""

from __future__ import annotations

from email import policy
from email.parser import BytesParser

from .base import ArtifactParser, chunk_text, summary
from .models import ArtifactSummary, EvidenceChunk


class EmailParser(ArtifactParser):
    kind = "email"
    extensions = ("eml",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            message = BytesParser(policy=policy.default).parsebytes(data)
        except Exception as exc:
            return summary(path, self.kind, "failed", data, warnings=[f"邮件解析失败: {exc}"])
        header_names = ("From", "To", "Cc", "Date", "Subject", "Message-ID")
        headers = {key: str(message.get(key, "")) for key in header_names}
        attachments: list[dict[str, object]] = []
        body_parts: list[str] = []
        for part in message.walk():
            if part.is_multipart():
                continue
            disposition = part.get_content_disposition()
            filename = part.get_filename()
            if disposition == "attachment" or filename:
                attachments.append(
                    {
                        "filename": filename,
                        "content_type": part.get_content_type(),
                        "size": len(part.get_payload(decode=True) or b""),
                    }
                )
                continue
            if part.get_content_type() == "text/plain":
                try:
                    body_parts.append(part.get_content())
                except Exception:
                    payload = part.get_payload(decode=True)
                    if isinstance(payload, bytes):
                        body_parts.append(payload.decode("utf-8", errors="replace"))
        text = "\n".join(body_parts)
        chunks = [
            EvidenceChunk(
                id=f"{path}:headers",
                text="\n".join(f"{key}: {value}" for key, value in headers.items()),
                source_ref="headers",
                kind="metadata",
            )
        ]
        chunks.extend(chunk_text(text, "body"))
        return summary(
            path,
            self.kind,
            "complete",
            data,
            metadata={"headers": headers, "attachments": attachments},
            chunks=chunks,
        )
