"""IFC 与 DXF CAD 文件解析。"""

from __future__ import annotations

import os
import tempfile
from collections import Counter

from .base import ArtifactParser, summary
from .models import ArtifactSummary, EvidenceChunk


class IFCParser(ArtifactParser):
    kind = "cad_ifc"
    extensions = ("ifc",)

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            import ifcopenshell
        except ImportError:
            return summary(path, self.kind, "unsupported", data, warnings=["缺少 ifcopenshell"])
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
            for unit in model.by_type("IfcUnitAssignment")[:20]:
                for item in unit.Units:
                    unit_type = item.is_a()
                    name = getattr(item, "Name", "")
                    prefix = getattr(item, "Prefix", "")
                    units.append({"type": unit_type, "name": str(name), "prefix": str(prefix)})
            sample: list[dict[str, str]] = []
            for entity in model:
                scanned += 1
                if scanned > 200_000:
                    warnings.append("IFC 实体超过 200000，仅统计前 200000 个")
                    break
                counts[entity.is_a()] += 1
                if len(sample) < 300 and entity.is_a() in structural_types:
                    sample.append(
                        {
                            "type": entity.is_a(),
                            "global_id": getattr(entity, "GlobalId", ""),
                            "name": getattr(entity, "Name", ""),
                        }
                    )
            chunks = [
                EvidenceChunk(
                    id=f"{path}:entities",
                    text="\n".join(
                        f"{entity['type']} {entity['global_id']} {entity['name']}"
                        for entity in sample
                    ),
                    source_ref="ifc:entities",
                    metadata={"sample": sample},
                )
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
                    "entity_types": dict(counts.most_common(50)),
                    "units": units,
                },
                chunks=chunks,
                warnings=warnings,
            )
        except Exception as exc:
            return summary(path, self.kind, "failed", data, warnings=[f"IFC 解析失败: {exc}"])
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
            return summary(path, self.kind, "unsupported", data, warnings=["缺少 ezdxf"])
        temporary_path = ""
        try:
            with tempfile.NamedTemporaryFile(suffix=".dxf", delete=False) as handle:
                handle.write(data)
                temporary_path = handle.name
            document = ezdxf.readfile(temporary_path)
            counts: Counter[str] = Counter()
            warnings: list[str] = []
            scanned = 0
            for entity in document.modelspace():
                scanned += 1
                if scanned > 200_000:
                    warnings.append("DXF 实体超过 200000，仅统计前 200000 个")
                    break
                counts[entity.dxftype()] += 1
            layers = [
                {"name": layer.dxf.name, "color": layer.dxf.color, "linetype": layer.dxf.linetype}
                for layer in document.layers
            ]
            if len(layers) > 500:
                warnings.append("DXF 图层超过 500，仅记录前 500 个")
                layers = layers[:500]
            units = document.header.get("$INSUNITS")
            chunks = [
                EvidenceChunk(
                    id=f"{path}:modelspace",
                    text="\n".join(
                        f"{name}: {count}" for name, count in counts.most_common(100)
                    ),
                    source_ref="dxf:modelspace",
                    metadata={"entity_counts": dict(counts)},
                )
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
                    "entity_count_truncated": bool(warnings),
                    "entity_types": dict(counts.most_common(50)),
                },
                chunks=chunks,
                warnings=warnings,
            )
        except Exception as exc:
            return summary(path, self.kind, "failed", data, warnings=[f"DXF 解析失败: {exc}"])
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
        return summary(
            path,
            self.kind,
            "unsupported",
            data,
            warnings=["DWG 需要外部转换器；优先使用任务提供的 DXF/IFC 或 MCP"],
        )
