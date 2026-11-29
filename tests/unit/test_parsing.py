"""PDF、Excel、EML、CAD 与图片解析测试。"""

from __future__ import annotations

import contextlib
import json
import zipfile
from email.message import EmailMessage
from io import BytesIO, StringIO
from pathlib import Path

import pytest

from astraea_agent.parsing import ArtifactParsingService
from astraea_agent.tools.workspace import _CONTAINER_EXTRACT_SCRIPT


def _service() -> ArtifactParsingService:
    return ArtifactParsingService()


def test_text_and_json_parser() -> None:
    result = _service().parse("/app/data.json", b'{"length": 1200, "unit": "mm"}')
    assert result.status == "complete"
    assert result.metadata["top_level_keys"] == ["length", "unit"]
    assert result.chunks


def test_excel_parser_extracts_formula_and_units() -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Calc"
    sheet["A1"] = "Length"
    sheet["B1"] = "1200 mm"
    sheet["A2"] = "Area"
    sheet["B2"] = "=B1*2"
    stream = BytesIO()
    workbook.save(stream)
    result = _service().parse("/app/calc.xlsx", stream.getvalue())
    assert result.status == "complete"
    assert result.metadata["sheets"][0]["name"] == "Calc"
    text = result.render_text()
    assert "formula:=B1*2" in text
    assert any(item.unit == "mm" for item in result.quantities)


def test_email_parser_extracts_headers_and_body() -> None:
    message = EmailMessage()
    message["From"] = "a@example.com"
    message["To"] = "b@example.com"
    message["Subject"] = "工程审查"
    message["Message-ID"] = "<test@example.com>"
    message.set_content("荷载为 45 kN，请复核。")
    result = _service().parse("/app/mail.eml", message.as_bytes())
    assert result.status == "complete"
    assert result.metadata["headers"]["Subject"] == "工程审查"
    assert "45 kN" in result.render_text()


def test_image_parser_returns_metadata_and_ocr_warning() -> None:
    from PIL import Image

    image = Image.new("RGB", (32, 16), color="white")
    stream = BytesIO()
    image.save(stream, format="PNG")
    result = _service().parse("/app/image.png", stream.getvalue())
    assert result.metadata["width"] == 32
    assert result.metadata["height"] == 16
    assert result.status in {"complete", "partial"}


def test_gif_parser_returns_image_metadata() -> None:
    from PIL import Image

    image = Image.new("RGB", (32, 16), color="white")
    stream = BytesIO()
    image.save(stream, format="GIF")
    result = _service().parse("/app/image.gif", stream.getvalue())
    assert result.kind == "image"
    assert result.metadata["format"] == "GIF"
    assert result.metadata["width"] == 32


def test_image_ocr_preserves_complete_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import Image

    expected = "ocr-" + "x" * 25_000
    monkeypatch.setattr(
        "pytesseract.image_to_string", lambda image, timeout: expected
    )
    image = Image.new("RGB", (32, 16), color="white")
    stream = BytesIO()
    image.save(stream, format="PNG")
    result = _service().parse("/app/scanned.png", stream.getvalue())
    assert result.chunks[0].text == expected


def test_json_metadata_preserves_all_top_level_keys() -> None:
    payload = {f"key_{index}": index for index in range(150)}
    result = _service().parse("/app/many-keys.json", json.dumps(payload).encode("utf-8"))
    assert result.metadata["top_level_keys"] == list(payload)


def test_quantity_extraction_has_no_hidden_count_cap() -> None:
    text = "\n".join(f"value_{index}={index} mm" for index in range(600))
    result = _service().parse("/app/quantities.txt", text.encode("utf-8"))
    assert len(result.quantities) == 600


def test_email_parser_records_every_attachment() -> None:
    message = EmailMessage()
    message["Subject"] = "attachments"
    message.set_content("body")
    for index in range(101):
        message.add_attachment(
            b"x",
            maintype="application",
            subtype="octet-stream",
            filename=f"file-{index}.bin",
        )
    result = _service().parse("/app/mail.eml", message.as_bytes())
    assert result.status == "complete"
    assert len(result.metadata["attachments"]) == 101


def test_archive_probe_preserves_all_entries_and_text(tmp_path: Path) -> None:
    archive_path = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for index in range(501):
            archive.writestr(f"file-{index}.txt", f"entry {index}")
        archive.writestr("large.txt", "head" + "x" * 450_000 + "tail")

    script = (
        _CONTAINER_EXTRACT_SCRIPT.replace("{PATH!r}", repr(str(archive_path)))
        .replace("{PAGES!r}", repr(None))
        .replace("{SHEET!r}", repr(None))
    )
    output = StringIO()
    with contextlib.redirect_stdout(output):
        exec(compile(script, "<container-probe>", "exec"), {})
    payload = json.loads(output.getvalue())

    assert "file-500.txt" in payload["text"]
    assert payload["text"].endswith("tail")
    assert "entry 500" in payload["text"]


def test_pdf_parser_handles_blank_page() -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    stream = BytesIO()
    writer.write(stream)
    result = _service().parse("/app/blank.pdf", stream.getvalue())
    assert result.metadata["pages"] == 1
    assert result.status == "partial"
    assert result.warnings


def test_dxf_parser_counts_entities() -> None:
    import ezdxf

    document = ezdxf.new("R2010")
    document.modelspace().add_line((0, 0), (1, 0))
    stream = StringIO()
    document.write(stream)
    result = _service().parse("/app/drawing.dxf", stream.getvalue().encode("utf-8"))
    assert result.status == "complete"
    assert result.metadata["entity_count"] >= 1
    assert "LINE" in result.metadata["entity_types"]


def test_legacy_xls_is_explicitly_unsupported() -> None:
    result = _service().parse("/app/legacy.xls", b"not-an-xlsx")
    assert result.status == "unsupported"
    assert result.kind == "excel"
    assert any("converted to .xlsx" in warning for warning in result.warnings)


def test_unknown_binary_is_unsupported() -> None:
    result = _service().parse("/app/file.bin", b"\x00\xff\x10")
    assert result.status == "unsupported"


def test_excel_beyond_legacy_limits_is_complete() -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Large"
    sheet["A501"] = "beyond limit"
    stream = BytesIO()
    workbook.save(stream)
    result = _service().parse("/app/large.xlsx", stream.getvalue())
    assert result.status == "complete"
    assert any("beyond limit" in chunk.text for chunk in result.chunks)
    assert not any("exceeds 500 rows" in warning for warning in result.warnings)


def test_text_parser_preserves_content_beyond_legacy_limit() -> None:
    text = "head\n" + "x" * 250_000 + "\ntail"
    result = _service().parse("/app/large.txt", text.encode("utf-8"))

    assert result.status == "complete"
    rendered = result.render_text()
    assert "tail" in rendered
    assert len(rendered) >= len(text)


@pytest.mark.asyncio
async def test_async_parser_uses_isolated_worker() -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active["A1"] = "1200 mm"
    stream = BytesIO()
    workbook.save(stream)
    result = await _service().parse_async("/app/async.xlsx", stream.getvalue())
    assert result.status == "complete"
    assert result.quantities[0].unit == "mm"
