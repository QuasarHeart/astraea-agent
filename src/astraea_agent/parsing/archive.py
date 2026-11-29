"""Lossless archive listing and recursive engineering-file extraction."""

from __future__ import annotations

import gzip
import tarfile
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path

from .base import ArtifactParser, suffix, summary
from .models import ArtifactSummary, EvidenceChunk


class ArchiveParser(ArtifactParser):
    kind = "archive"
    extensions = ("zip", "tar", "tgz", "gz", "7z", "rar")

    def _tar_members(self, data: bytes) -> list[tuple[str, bytes, int]]:
        with tarfile.open(fileobj=BytesIO(data), mode="r:*") as archive:
            members: list[tuple[str, bytes, int]] = []
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                handle = archive.extractfile(member)
                if handle is not None:
                    members.append((member.name, handle.read(), 0))
            return members

    def _members(self, path: str, data: bytes) -> tuple[str, list[tuple[str, bytes, int]]]:
        ext = suffix(path)
        if ext == "zip":
            with zipfile.ZipFile(BytesIO(data)) as archive:
                return "zip", [
                    (info.filename, archive.read(info), info.compress_size)
                    for info in archive.infolist()
                    if not info.is_dir()
                ]
        if ext in {"tar", "tgz"}:
            return "tar", self._tar_members(data)
        if ext == "gz":
            try:
                return "tar.gz", self._tar_members(data)
            except tarfile.ReadError:
                return "gzip", [(Path(path).stem, gzip.decompress(data), len(data))]
        if ext == "7z":
            try:
                import py7zr  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError("py7zr is required to read 7z archives") from exc
            with tempfile.NamedTemporaryFile(suffix=".7z", delete=False) as handle:
                handle.write(data)
                temporary_path = handle.name
            try:
                with py7zr.SevenZipFile(temporary_path, "r") as archive:
                    payloads = archive.read()
                return "7z", [
                    (
                        name,
                        payload.read() if hasattr(payload, "read") else bytes(payload),
                        0,
                    )
                    for name, payload in payloads.items()
                ]
            finally:
                Path(temporary_path).unlink(missing_ok=True)
        if ext == "rar":
            try:
                import rarfile  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError("rarfile is required to read RAR archives") from exc
            try:
                with rarfile.RarFile(BytesIO(data)) as archive:
                    return "rar", [
                        (
                            info.filename,
                            archive.read(info),
                            info.compress_size,
                        )
                        for info in archive.infolist()
                        if not info.is_dir()
                    ]
            except rarfile.RarCannotExec as exc:
                raise RuntimeError(
                    "RAR extraction requires unrar, 7z/7zz, or bsdtar"
                ) from exc
        raise ValueError(f"Unsupported archive suffix: {ext}")

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            archive_format, members = self._members(path, data)
        except RuntimeError as exc:
            return summary(path, self.kind, "unsupported", data, warnings=[str(exc)])
        except Exception as exc:
            return summary(
                path,
                self.kind,
                "failed",
                data,
                warnings=[f"Archive parsing failed: {type(exc).__name__}: {exc}"],
            )

        from .service import ArtifactParsingService

        service = ArtifactParsingService()
        entries: list[dict[str, object]] = []
        embedded: list[dict[str, object]] = []
        chunks: list[EvidenceChunk] = []
        warnings: list[str] = []
        for name, raw, compressed_size in members:
            entries.append(
                {
                    "name": name,
                    "size": len(raw),
                    "compressed_size": compressed_size,
                }
            )
            member_suffix = suffix(name)
            if member_suffix in service._by_extension:
                parsed = service.parse(name, raw)
                embedded.append(
                    {
                        "name": name,
                        "kind": parsed.kind,
                        "status": parsed.status,
                        "warnings": parsed.warnings,
                    }
                )
                warnings.extend(f"{name}: {warning}" for warning in parsed.warnings)
                for chunk in parsed.chunks:
                    chunks.append(
                        EvidenceChunk(
                            id=f"{path}:{name}:{chunk.id}",
                            text=chunk.text,
                            source_ref=f"{name}:{chunk.source_ref}",
                            kind=chunk.kind,
                            metadata={**chunk.metadata, "member": name},
                        )
                    )
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                warnings.append(f"{name}: unsupported binary member")
                continue
            chunks.append(
                EvidenceChunk(
                    id=f"{path}:{name}",
                    text=text,
                    source_ref=f"member:{name}",
                    metadata={"member": name},
                )
            )
        listing = "\n".join(
            f"{row['name']} ({row['size']} bytes)" for row in entries
        )
        chunks.insert(
            0,
            EvidenceChunk(
                id=f"{path}:members",
                text=listing,
                source_ref="archive:members",
                kind="metadata",
            ),
        )
        return summary(
            path,
            self.kind,
            "partial" if warnings else "complete",
            data,
            metadata={
                "format": archive_format,
                "member_count": len(entries),
                "entries": entries,
                "embedded": embedded,
            },
            chunks=chunks,
            warnings=warnings,
        )
