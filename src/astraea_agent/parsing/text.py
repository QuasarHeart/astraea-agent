"""Text, JSON, YAML, and CSV parsing."""

from __future__ import annotations

import json

from .base import ArtifactParser, chunk_text, summary
from .models import ArtifactSummary


def decode_text(data: bytes) -> tuple[str, str]:
    """Decodes text without silently replacing undecodable bytes."""
    try:
        return data.decode("utf-8-sig"), "utf-8-sig"
    except UnicodeDecodeError:
        pass
    try:
        from charset_normalizer import from_bytes
    except ImportError as exc:
        raise UnicodeDecodeError("utf-8", data, 0, 1, "charset-normalizer is unavailable") from exc
    matches = list(from_bytes(data))
    if matches and all(match.chaos == 0 and match.coherence == 0 for match in matches):
        try:
            return data.decode("cp1252"), "cp1252"
        except UnicodeDecodeError:
            pass
    match = matches[0] if matches else None
    if match is None or match.encoding is None:
        raise UnicodeDecodeError("unknown", data, 0, 1, "text encoding could not be detected")
    return str(match), match.encoding


class TextParser(ArtifactParser):
    kind = "text"
    extensions = ("txt", "md", "csv", "json", "yaml", "yml", "xml", "py")

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            text, encoding = decode_text(data)
        except UnicodeDecodeError as exc:
            return summary(path, self.kind, "failed", data, warnings=[str(exc)])
        metadata: dict[str, object] = {"encoding": encoding, "lines": text.count("\n") + 1}
        warnings: list[str] = []
        if path.lower().endswith(".json"):
            try:
                payload = json.loads(text.lstrip("\ufeff"))
                metadata["json_type"] = type(payload).__name__
                if isinstance(payload, dict):
                    metadata["top_level_keys"] = list(payload)
            except json.JSONDecodeError as exc:
                warnings.append(f"JSON parsing failed: {exc}")
        return summary(
            path,
            self.kind,
            "complete",
            data,
            metadata=metadata,
            chunks=chunk_text(text, path),
            warnings=warnings,
        )
