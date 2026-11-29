"""FreeCAD FCStd container and semantic metadata parsing."""

from __future__ import annotations

import contextlib
import os
import tempfile
import zipfile
from io import BytesIO
from typing import Any
from xml.etree import ElementTree

from .base import ArtifactParser, summary
from .models import ArtifactSummary, EvidenceChunk, ParseStatus


def _freecad_metadata(data: bytes) -> dict[str, Any] | None:
    try:
        import FreeCAD  # type: ignore[import-not-found]
    except ImportError:
        return None
    temporary_path = ""
    document = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".FCStd", delete=False) as handle:
            handle.write(data)
            temporary_path = handle.name
        document = FreeCAD.openDocument(temporary_path)
        objects: list[dict[str, Any]] = []
        invalid: list[str] = []
        for obj in document.Objects:
            row: dict[str, Any] = {
                "name": str(getattr(obj, "Name", "")),
                "label": str(getattr(obj, "Label", "")),
                "type": str(getattr(obj, "TypeId", type(obj).__name__)),
            }
            shape = getattr(obj, "Shape", None)
            if shape is not None:
                try:
                    row["shape_valid"] = bool(shape.isValid())
                    row["shape_null"] = bool(shape.isNull())
                    if not row["shape_null"]:
                        box = shape.BoundBox
                        row["bounding_box"] = {
                            "xmin": float(box.XMin),
                            "ymin": float(box.YMin),
                            "zmin": float(box.ZMin),
                            "xmax": float(box.XMax),
                            "ymax": float(box.YMax),
                            "zmax": float(box.ZMax),
                        }
                    if not row["shape_valid"]:
                        invalid.append(row["name"])
                except Exception as exc:
                    row["shape_error"] = f"{type(exc).__name__}: {exc}"
            objects.append(row)
        return {
            "freecad_version": str(getattr(FreeCAD, "Version", "")),
            "object_count": len(objects),
            "objects": objects,
            "invalid_objects": invalid,
        }
    except Exception as exc:
        return {"freecad_error": f"{type(exc).__name__}: {exc}"}
    finally:
        if document is not None:
            with contextlib.suppress(Exception):
                FreeCAD.closeDocument(document.Name)
        if temporary_path:
            with contextlib.suppress(OSError):
                os.unlink(temporary_path)


class FCStdParser(ArtifactParser):
    kind = "cad_fcstd"
    extensions = ("fcstd",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            archive = zipfile.ZipFile(BytesIO(data))
        except zipfile.BadZipFile:
            return summary(
                path,
                self.kind,
                "failed",
                data,
                warnings=["FCStd is not a ZIP container"],
            )
        entries: list[dict[str, object]] = []
        chunks: list[EvidenceChunk] = []
        warnings: list[str] = []
        xml_objects: list[dict[str, str]] = []
        with archive:
            for info in archive.infolist():
                if info.is_dir():
                    continue
                entries.append(
                    {
                        "name": info.filename,
                        "size": info.file_size,
                        "compressed_size": info.compress_size,
                    }
                )
                try:
                    raw = archive.read(info)
                except Exception as exc:
                    warnings.append(f"{info.filename}: {type(exc).__name__}: {exc}")
                    continue
                if info.filename == "Document.xml":
                    try:
                        root = ElementTree.fromstring(raw)
                        for node in root.iter():
                            if node.tag.rsplit("}", 1)[-1] == "Object":
                                xml_objects.append(
                                    {key: str(value) for key, value in node.attrib.items()}
                                )
                    except Exception as exc:
                        warnings.append(f"Document.xml: {type(exc).__name__}: {exc}")
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                chunks.append(
                    EvidenceChunk(
                        id=f"{path}:{info.filename}",
                        text=text,
                        source_ref=f"member:{info.filename}",
                        metadata={"member": info.filename},
                    )
                )
        listing = "\n".join(f"{row['name']} ({row['size']} bytes)" for row in entries)
        chunks.insert(
            0,
            EvidenceChunk(
                id=f"{path}:members",
                text=listing,
                source_ref="archive:members",
                kind="metadata",
            ),
        )
        semantic = _freecad_metadata(data)
        if semantic is None:
            warnings.append("FreeCAD Python modules unavailable; XML/container metadata only")
        elif semantic.get("freecad_error"):
            warnings.append(str(semantic["freecad_error"]))
        metadata: dict[str, Any] = {
            "format": "fcstd",
            "entries": entries,
            "xml_object_count": len(xml_objects),
            "xml_objects": xml_objects,
        }
        if semantic is not None:
            metadata.update(semantic)
        status: ParseStatus = "partial" if warnings else "complete"
        return summary(
            path,
            self.kind,
            status,
            data,
            metadata=metadata,
            chunks=chunks,
            warnings=warnings,
        )
