"""IFC and DXF CAD file parsing."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

from .base import ArtifactParser, summary
from .models import ArtifactSummary, EvidenceChunk


class IFCParser(ArtifactParser):
    kind = "cad_ifc"
    extensions = ("ifc",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            import ifcopenshell
        except ImportError:
            return summary(path, self.kind, "unsupported", data, warnings=["Missing ifcopenshell"])
        temporary_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".ifc", delete=False) as handle:
                handle.write(data)
                temporary_path = handle.name
            model = ifcopenshell.open(temporary_path)
            counts: Counter[str] = Counter()
            warnings: list[str] = []
            scanned = 0
            structural_types = {
                "IfcWall",
                "IfcBeam",
                "IfcColumn",
                "IfcSlab",
                "IfcPipeSegment",
                "IfcCableCarrierSegment",
            }
            units: list[dict[str, str]] = []
            for unit in model.by_type("IfcUnitAssignment"):
                for item in unit.Units:
                    unit_type = item.is_a()
                    name = getattr(item, "Name", "")
                    prefix = getattr(item, "Prefix", "")
                    units.append({"type": unit_type, "name": str(name), "prefix": str(prefix)})
            sample: list[dict[str, str]] = []
            for entity in model:
                scanned += 1
                counts[entity.is_a()] += 1
                if entity.is_a() in structural_types:
                    sample.append(
                        {
                            "type": entity.is_a(),
                            "global_id": getattr(entity, "GlobalId", ""),
                            "name": getattr(entity, "Name", ""),
                        }
                    )
            relationship_types = {
                name: count for name, count in counts.items() if name.startswith("IfcRel")
            }
            spatial_types = {
                name: count
                for name, count in counts.items()
                if name
                in {
                    "IfcSite",
                    "IfcBuilding",
                    "IfcBuildingStorey",
                    "IfcSpace",
                }
            }
            geometry_types = {
                name: count
                for name, count in counts.items()
                if name
                in {
                    "IfcShapeRepresentation",
                    "IfcGeometricRepresentationItem",
                    "IfcMappedItem",
                    "IfcBooleanResult",
                }
            }
            chunks = [
                EvidenceChunk(
                    id=f"{path}:entities",
                    text="\n".join(
                        f"{entity['type']} {entity['global_id']} {entity['name']}"
                        for entity in sample
                    ),
                    source_ref="ifc:entities",
                    metadata={"sample": sample},
                ),
                EvidenceChunk(
                    id=f"{path}:relationships",
                    text="\n".join(
                        f"{name}: {count}" for name, count in relationship_types.items()
                    ),
                    source_ref="ifc:relationships",
                    kind="metadata",
                ),
                EvidenceChunk(
                    id=f"{path}:spatial-structure",
                    text="\n".join(f"{name}: {count}" for name, count in spatial_types.items()),
                    source_ref="ifc:spatial-structure",
                    kind="metadata",
                ),
            ]
            return summary(
                path,
                self.kind,
                "partial" if warnings else "complete",
                data,
                metadata={
                    "schema": model.schema,
                    "entity_count": scanned,
                    "entity_count_truncated": bool(warnings),
                    "entity_types": dict(counts),
                    "relationship_types": relationship_types,
                    "spatial_types": spatial_types,
                    "geometry_types": geometry_types,
                    "property_set_count": counts.get("IfcPropertySet", 0),
                    "units": units,
                },
                chunks=chunks,
                warnings=warnings,
            )
        except Exception as exc:
            return summary(path, self.kind, "failed", data, warnings=[f"IFC parsing failed: {exc}"])
        finally:
            if temporary_path:
                try:
                    os.unlink(temporary_path)
                except OSError:
                    pass


class DXFParser(ArtifactParser):
    kind = "cad_dxf"
    extensions = ("dxf",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            import ezdxf
        except ImportError:
            return summary(path, self.kind, "unsupported", data, warnings=["Missing ezdxf"])
        temporary_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as handle:
                handle.write(data)
                temporary_path = handle.name
            document = ezdxf.readfile(temporary_path)
            counts: Counter[str] = Counter()
            paperspace_counts: Counter[str] = Counter()
            warnings: list[str] = []
            scanned = 0
            dimensions = 0
            for entity in document.modelspace():
                scanned += 1
                counts[entity.dxftype()] += 1
                if entity.dxftype() == "DIMENSION":
                    dimensions += 1
            for entity in document.paperspace():
                paperspace_counts[entity.dxftype()] += 1
            blocks = [
                {
                    "name": block.name,
                    "entity_count": len(block),
                    "base_point": str(
                        getattr(getattr(block.block, "dxf", None), "base_point", "")
                    ),
                }
                for block in document.blocks
                if not block.name.startswith("*")
            ]
            layers = [
                {"name": layer.dxf.name, "color": layer.dxf.color, "linetype": layer.dxf.linetype}
                for layer in document.layers
            ]
            units = document.header.get("$INSUNITS")
            extents = {
                "min": str(document.header.get("$EXTMIN", "")),
                "max": str(document.header.get("$EXTMAX", "")),
            }
            chunks = [
                EvidenceChunk(
                    id=f"{path}:modelspace",
                    text="\n".join(f"{name}: {count}" for name, count in counts.most_common()),
                    source_ref="dxf:modelspace",
                    metadata={"entity_counts": dict(counts)},
                ),
                EvidenceChunk(
                    id=f"{path}:paperspace",
                    text="\n".join(
                        f"{name}: {count}" for name, count in paperspace_counts.most_common()
                    ),
                    source_ref="dxf:paperspace",
                    kind="metadata",
                    metadata={"entity_counts": dict(paperspace_counts)},
                ),
                EvidenceChunk(
                    id=f"{path}:blocks",
                    text="\n".join(
                        f"{block['name']}: {block['entity_count']}" for block in blocks
                    ),
                    source_ref="dxf:blocks",
                    kind="metadata",
                    metadata={"blocks": blocks},
                ),
            ]
            return summary(
                path,
                self.kind,
                "partial" if warnings else "complete",
                data,
                metadata={
                    "dxf_version": document.dxfversion,
                    "units_code": units,
                    "layers": layers,
                    "entity_count": scanned,
                    "paperspace_entity_count": sum(paperspace_counts.values()),
                    "paperspace_entity_types": dict(paperspace_counts),
                    "dimension_count": dimensions,
                    "blocks": blocks,
                    "extents": extents,
                    "entity_count_truncated": bool(warnings),
                    "entity_types": dict(counts),
                },
                chunks=chunks,
                warnings=warnings,
            )
        except Exception as exc:
            return summary(path, self.kind, "failed", data, warnings=[f"DXF parsing failed: {exc}"])
        finally:
            if temporary_path:
                try:
                    os.unlink(temporary_path)
                except OSError:
                    pass


class DWGParser(ArtifactParser):
    kind = "cad_dwg"
    extensions = ("dwg",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        converter_name, converter = next(
            (
                (name, shutil.which(name))
                for name in ("ODAFileConverter", "dwg2dxf")
                if shutil.which(name)
            ),
            ("", ""),
        )
        if not converter:
            return summary(
                path,
                self.kind,
                "unsupported",
                data,
                warnings=[
                    "DWG requires ODAFileConverter or dwg2dxf; install a converter "
                    "or provide the task's DXF/IFC/MCP equivalent"
                ],
            )
        with tempfile.TemporaryDirectory(prefix="astraea-dwg-") as temporary:
            root = Path(temporary)
            source = root / "input.dwg"
            source.write_bytes(data)
            output_dir = root / "out"
            output_dir.mkdir()
            if converter_name == "ODAFileConverter":
                command = [
                    converter,
                    str(root),
                    str(output_dir),
                    "ACAD2018",
                    "DXF",
                    "0",
                    "1",
                ]
                expected = output_dir / "input.dxf"
            else:
                expected = output_dir / "input.dxf"
                command = [converter, "-o", str(expected), str(source)]
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                return summary(
                    path,
                    self.kind,
                    "failed",
                    data,
                    warnings=[f"DWG converter failed: {type(exc).__name__}: {exc}"],
                )
            if result.returncode != 0 or not expected.is_file():
                detail = (result.stderr or result.stdout or "no DXF output").strip()
                return summary(
                    path,
                    self.kind,
                    "failed",
                    data,
                    warnings=[f"DWG converter {converter_name} failed: {detail}"],
                )
            converted = DXFParser().parse(str(expected), expected.read_bytes())
            converted.path = path
            converted.kind = self.kind
            dxf_metadata = dict(converted.metadata)
            converted.metadata.update(
                {"source_format": "dwg", "converter": converter_name, "dxf": dxf_metadata}
            )
            return converted
