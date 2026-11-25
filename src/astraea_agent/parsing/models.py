"""Unified parser output model."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from ..contracts import Quantity

ParseStatus = Literal["complete", "partial", "unsupported", "failed"]


@dataclass(slots=True)
class EvidenceChunk:
    id: str
    text: str
    source_ref: str
    kind: str = "text"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ArtifactSummary:
    path: str
    kind: str
    status: ParseStatus
    size: int
    sha256: str
    metadata: dict[str, Any] = field(default_factory=dict)
    chunks: list[EvidenceChunk] = field(default_factory=list)
    quantities: list[Quantity] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def render_text(self, limit: int = 20_000) -> str:
        lines = [
            f"artifact: {self.path}",
            f"kind: {self.kind}",
            f"status: {self.status}",
            f"size: {self.size} bytes",
            f"sha256: {self.sha256}",
        ]
        if self.metadata:
            lines.append(f"metadata: {self.metadata}")
        if self.quantities:
            lines.append(
                "quantities: "
                + "; ".join(
                    f"{item.symbol or 'value'}={item.value:g} {item.unit} "
                    f"dim={item.dimension} source={item.source}"
                    for item in self.quantities[:50]
                )
            )
        for warning in self.warnings:
            lines.append(f"warning: {warning}")
        lines.append("--- content ---")
        body = "\n\n".join(f"[{chunk.source_ref}]\n{chunk.text}" for chunk in self.chunks)
        if len(body) > limit:
            body = body[:limit] + "\n...[content truncated]"
        lines.append(body)
        return "\n".join(lines)

    def tool_metadata(self) -> dict[str, Any]:
        return {
            "artifact": {
                "path": self.path,
                "kind": self.kind,
                "status": self.status,
                "size": self.size,
                "sha256": self.sha256,
                "metadata": self.metadata,
                "chunk_count": len(self.chunks),
                "quantities": [item.model_dump() for item in self.quantities[:100]],
                "warnings": self.warnings,
            }
        }
