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
        warnings: list[str] = []
        for part_index, part in enumerate(message.walk()):
            if part_index >= 1000:
                warnings.append("MIME 部分超过 1000，停止遍历")
                break
            if part.is_multipart():
                continue
            disposition = part.get_content_disposition()
            filename = part.get_filename()
            if disposition == "attachment" or filename:
                if len(attachments) >= 100:
                    warnings.append("附件超过 100，仅记录前 100 个")
                    continue
                raw_payload = part.get_payload()
                if isinstance(raw_payload, str) and len(raw_payload) > 14 * 1024 * 1024:
                    size: int | None = None
                    warnings.append(f"附件 {filename} 过大，未解码")
                else:
                    size = len(part.get_payload(decode=True) or b"")
                attachments.append(
                    {
                        "filename": filename,
                        "content_type": part.get_content_type(),
                        "size": size,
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
        if len(text) > 200_000:
            warnings.append("邮件正文超过 200000 字符，已截断")
            text = text[:200_000]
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
            "partial" if warnings else "complete",
            data,
            metadata={"headers": headers, "attachments": attachments},
            chunks=chunks,
            warnings=warnings,
        )
