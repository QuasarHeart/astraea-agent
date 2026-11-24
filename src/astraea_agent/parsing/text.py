"""文本、JSON、YAML 与 CSV 解析。"""

from __future__ import annotations

import json

from .base import ArtifactParser, chunk_text, summary
from .models import ArtifactSummary


class TextParser(ArtifactParser):
    kind = "text"
    extensions = ("txt", "md", "csv", "json", "yaml", "yml", "xml", "html", "py")

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            return summary(path, self.kind, "failed", data, warnings=[str(exc)])
        metadata: dict[str, object] = {"encoding": "utf-8", "lines": text.count("\n") + 1}
        warnings: list[str] = []
        if path.lower().endswith(".json"):
            try:
                payload = json.loads(text)
                metadata["json_type"] = type(payload).__name__
                if isinstance(payload, dict):
                    metadata["top_level_keys"] = list(payload)[:100]
            except json.JSONDecodeError as exc:
                warnings.append(f"JSON 解析失败: {exc}")
        if len(text) > 200_000:
            warnings.append("文本超过 200000 字符，仅索引前 200000 字符")
            text = text[:200_000]
        return summary(
            path,
            self.kind,
            "partial" if warnings else "complete",
            data,
            metadata=metadata,
            chunks=chunk_text(text, path),
            warnings=warnings,
        )
