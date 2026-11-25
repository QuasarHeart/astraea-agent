"""Parser protocol and shared helper functions."""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from pathlib import PurePosixPath
from typing import Any

from ..contracts import Quantity
from .models import ArtifactSummary, EvidenceChunk, ParseStatus
from .units import parse_quantities


class ArtifactParser(ABC):
    kind: str
    extensions: tuple[str, ...]

    @abstractmethod
    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        """Parse file bytes."""


def summary(
    path: str,
    kind: str,
    status: ParseStatus,
    data: bytes,
    metadata: dict[str, Any] | None = None,
    chunks: list[EvidenceChunk] | None = None,
    warnings: list[str] | None = None,
) -> ArtifactSummary:
    quantities: list[Quantity] = []
    for chunk in chunks or []:
        remaining = 500 - len(quantities)
        if remaining <= 0:
            break
        quantities.extend(parse_quantities(chunk.text, chunk.source_ref, limit=remaining))
    return ArtifactSummary(
        path=path,
        kind=kind,
        status=status,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        metadata=metadata or {},
        chunks=chunks or [],
        quantities=quantities[:500],
        warnings=warnings or [],
    )


def chunk_text(text: str, source_prefix: str, size: int = 4000) -> list[EvidenceChunk]:
    chunks: list[EvidenceChunk] = []
    for offset in range(0, len(text), size):
        part = text[offset : offset + size]
        if not part.strip():
            continue
        chunks.append(
            EvidenceChunk(
                id=f"{source_prefix}:{offset // size + 1}",
                text=part,
                source_ref=f"{source_prefix}:chars:{offset}-{offset + len(part)}",
            )
        )
    return chunks


def suffix(path: str) -> str:
    return PurePosixPath(path).suffix.lower().lstrip(".")
