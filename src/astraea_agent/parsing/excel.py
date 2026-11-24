"""Excel 工作表、公式与缓存值解析。"""

from __future__ import annotations

from io import BytesIO

from .base import ArtifactParser, summary
from .models import ArtifactSummary, EvidenceChunk


class ExcelParser(ArtifactParser):
    kind = "excel"
    extensions = ("xlsx", "xlsm", "xls")

    def parse(self, path: str, data: bytes) -> ArtifactSummary:
        try:
            from openpyxl import load_workbook  # type: ignore[import-untyped]
        except ImportError:
            return summary(path, self.kind, "unsupported", data, warnings=["缺少 openpyxl"])
        if path.lower().endswith(".xls"):
            return summary(
                path,
                self.kind,
                "unsupported",
                data,
                warnings=["旧版 .xls 需先转换为 .xlsx"],
            )
        try:
            workbook = load_workbook(BytesIO(data), data_only=False, read_only=True)
            cached = load_workbook(BytesIO(data), data_only=True, read_only=True)
            chunks: list[EvidenceChunk] = []
            warnings: list[str] = []
            sheet_meta: list[dict[str, object]] = []
            for sheet in workbook.worksheets[:50]:
                cached_sheet = cached[sheet.title]
                lines: list[str] = []
                for row_index, row in enumerate(sheet.iter_rows(max_row=500, max_col=100)):
                    if row_index >= 500:
                        warnings.append(f"{sheet.title} 超过 500 行，仅解析前 500 行")
                        break
                    for column_index, cell in enumerate(row):
                        if column_index >= 100:
                            break
                        if cell.value is None:
                            continue
                        value = cell.value
                        cached_value = cached_sheet.cell(cell.row, cell.column).value
                        if isinstance(value, str) and value.startswith("="):
                            lines.append(
                                f"{cell.coordinate}={cached_value!r} [formula:{value}]"
                            )
                        else:
                            lines.append(f"{cell.coordinate}={value!r}")
                sheet_meta.append(
                    {
                        "name": sheet.title,
                        "state": sheet.sheet_state,
                        "max_row": sheet.max_row,
                        "max_column": sheet.max_column,
                    }
                )
                if lines:
                    chunks.append(
                        EvidenceChunk(
                            id=f"{path}:sheet:{sheet.title}",
                            text="\n".join(lines)[:30000],
                            source_ref=f"sheet:{sheet.title}",
                            metadata={"sheet": sheet.title},
                        )
                    )
            if len(workbook.worksheets) > 50:
                warnings.append("工作簿超过 50 个工作表，仅解析前 50 个")
            if getattr(workbook, "_external_links", []):
                warnings.append("工作簿包含外部链接")
            metadata = {
                "sheets": sheet_meta,
                "defined_names": list(workbook.defined_names)[:100],
            }
            return summary(
                path,
                self.kind,
                "partial" if warnings else "complete",
                data,
                metadata=metadata,
                chunks=chunks,
                warnings=warnings,
            )
        except Exception as exc:
            return summary(path, self.kind, "failed", data, warnings=[f"Excel 解析失败: {exc}"])
