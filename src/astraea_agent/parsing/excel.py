"""Excel sheet, formula, and cached-value parsing."""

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
            return summary(path, self.kind, "unsupported", data, warnings=["Missing openpyxl"])
        if path.lower().endswith(".xls"):
            return summary(
                path,
                self.kind,
                "unsupported",
                data,
                warnings=["Legacy .xls must be converted to .xlsx first"],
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
                max_row = int(sheet.max_row or 0)
                max_column = int(sheet.max_column or 0)
                if max_row > 500:
                    warnings.append(f"{sheet.title} exceeds 500 rows; parsing only the first 500")
                if max_column > 100:
                    warnings.append(
                        f"{sheet.title} exceeds 100 columns; parsing only the first 100"
                    )
                rows = sheet.iter_rows(max_row=min(max_row, 500), max_col=min(max_column, 100))
                for row in rows:
                    for cell in row:
                        if cell.value is None:
                            continue
                        value = cell.value
                        cached_value = cached_sheet.cell(cell.row, cell.column).value
                        if isinstance(value, str) and value.startswith("="):
                            lines.append(f"{cell.coordinate}={cached_value!r} [formula:{value}]")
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
                    text = "\n".join(lines)
                    if len(text) > 30_000:
                        warnings.append(f"{sheet.title} text exceeds 30000 chars; truncated")
                        text = text[:30_000]
                    chunks.append(
                        EvidenceChunk(
                            id=f"{path}:sheet:{sheet.title}",
                            text=text,
                            source_ref=f"sheet:{sheet.title}",
                            metadata={"sheet": sheet.title},
                        )
                    )
            if len(workbook.worksheets) > 50:
                warnings.append("Workbook exceeds 50 sheets; parsing only the first 50")
            if getattr(workbook, "_external_links", []):
                warnings.append("Workbook contains external links")
            metadata = {
                "sheets": sheet_meta,
                "defined_names": list(workbook.defined_names)[:100],
            }
            workbook.close()
            cached.close()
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
            return summary(
                path, self.kind, "failed", data, warnings=[f"Excel parsing failed: {exc}"]
            )
