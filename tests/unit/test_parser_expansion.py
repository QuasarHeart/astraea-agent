from __future__ import annotations

import gzip
import io
import sys
import tarfile
import zipfile
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest

from astraea_agent.parsing import ArtifactParsingService, fcstd, html
from astraea_agent.parsing.cad import DWGParser


def _service() -> ArtifactParsingService:
    return ArtifactParsingService()


def test_dwg_reports_missing_converter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("astraea_agent.parsing.cad.shutil.which", lambda name: None)
    result = DWGParser().parse("/app/drawing.dwg", b"dwg")
    assert result.status == "unsupported"
    assert "ODAFileConverter" in result.warnings[0]


def test_dwg_uses_external_converter(monkeypatch: pytest.MonkeyPatch) -> None:
    import ezdxf

    monkeypatch.setattr(
        "astraea_agent.parsing.cad.shutil.which", lambda name: f"/tools/{name}"
    )

    def fake_run(command, **kwargs):
        output = Path(command[2]) / "input.dxf"
        document = ezdxf.new("R2010")
        document.modelspace().add_line((0, 0), (1, 1))
        document.saveas(output)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("astraea_agent.parsing.cad.subprocess.run", fake_run)
    result = DWGParser().parse("/app/drawing.dwg", b"dwg")
    assert result.status == "complete"
    assert result.kind == "cad_dwg"
    assert result.metadata["converter"] == "ODAFileConverter"
    assert result.metadata["dxf"]["entity_count"] == 1


def test_pdf_uses_ocr_for_blank_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    stream = io.BytesIO()
    writer.write(stream)
    monkeypatch.setattr(
        "pytesseract.image_to_string", lambda image, timeout: "scored scanned drawing"
    )

    result = _service().parse("/app/scan.pdf", stream.getvalue())
    assert result.status == "complete"
    assert result.metadata["ocr_pages"] == [1]
    assert "scored scanned drawing" in result.render_text()


def test_fcstd_parses_document_xml_without_freecad(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fcstd, "_freecad_metadata", lambda data: None)
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "Document.xml",
            '<Document><Objects><Object type="Part::Feature" name="Box" id="1"/>'
            "</Objects></Document>",
        )
        archive.writestr("GuiDocument.xml", "<Document>gui</Document>")

    result = _service().parse("/app/model.FCStd", stream.getvalue())
    assert result.status == "partial"
    assert result.metadata["xml_object_count"] == 1
    assert result.metadata["xml_objects"][0]["name"] == "Box"
    assert "gui" in result.render_text()


def test_zip_archive_recursively_parses_nested_gzip() -> None:
    nested = gzip.compress(b"nested engineering note")
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("notes.txt", b"outer note")
        archive.writestr("nested/note.gz", nested)

    result = _service().parse("/app/bundle.zip", stream.getvalue())
    assert result.status == "complete"
    assert result.metadata["member_count"] == 2
    assert "outer note" in result.render_text()
    assert "nested engineering note" in result.render_text()


def test_tar_archive_lists_and_parses_all_members() -> None:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        for index in range(501):
            payload = f"entry {index}".encode()
            info = tarfile.TarInfo(f"file-{index}.txt")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))

    result = _service().parse("/app/bundle.tar", stream.getvalue())
    assert result.status == "complete"
    assert result.metadata["member_count"] == 501
    assert "file-500.txt" in result.render_text()
    assert "entry 500" in result.render_text()


def test_7z_archive_parses_all_members() -> None:
    py7zr = pytest.importorskip("py7zr")
    stream = io.BytesIO()
    with py7zr.SevenZipFile(stream, "w") as archive:
        archive.writestr("seven zip engineering note", "notes.txt")
        archive.writestr('{"value": 7}', "data.json")

    result = _service().parse("/app/bundle.7z", stream.getvalue())
    assert result.status == "complete"
    assert result.metadata["member_count"] == 2
    assert "seven zip engineering note" in result.render_text()


def test_rar_archive_uses_external_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    info = SimpleNamespace(
        filename="note.txt",
        compress_size=4,
        is_dir=lambda: False,
    )

    class FakeRarFile:
        def __init__(self, source):
            self.source = source

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def infolist(self):
            return [info]

        def read(self, member):
            return b"rar engineering note"

    monkeypatch.setitem(
        sys.modules,
        "rarfile",
        SimpleNamespace(RarFile=FakeRarFile, RarCannotExec=RuntimeError),
    )
    result = _service().parse("/app/bundle.rar", b"rar")
    assert result.status == "complete"
    assert "rar engineering note" in result.render_text()


def test_docx_includes_body_tables_headers_and_footers() -> None:
    from docx import Document

    document = Document()
    document.add_paragraph("body engineering paragraph")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "load"
    table.cell(0, 1).text = "45 kN"
    document.sections[0].header.paragraphs[0].text = "header revision"
    document.sections[0].footer.paragraphs[0].text = "footer approval"
    stream = io.BytesIO()
    document.save(stream)

    result = _service().parse("/app/report.docx", stream.getvalue())
    rendered = result.render_text()
    assert result.status == "complete"
    assert "body engineering paragraph" in rendered
    assert "45 kN" in rendered
    assert "header revision" in rendered
    assert "footer approval" in rendered


def test_email_parses_html_body_and_supported_attachment() -> None:
    message = EmailMessage()
    message["Subject"] = "review"
    message.set_content("plain body")
    message.add_alternative("<html><body><p>html decision</p></body></html>", subtype="html")
    message.add_attachment(
        b"attachment engineering evidence",
        maintype="text",
        subtype="plain",
        filename="evidence.txt",
    )

    result = _service().parse("/app/mail.eml", message.as_bytes())
    assert result.status == "complete"
    assert "html decision" in result.render_text()
    assert "attachment engineering evidence" in result.render_text()
    assert result.metadata["attachments"][0]["status"] == "complete"


def test_html_static_semantics_and_dynamic_rendering(monkeypatch: pytest.MonkeyPatch) -> None:
    source = b"<html><head><title>Portal</title></head><body><h1>Static</h1></body></html>"
    static = _service().parse("/app/portal.html", source)
    assert static.status == "complete"
    assert static.metadata["title"] == "Portal"
    assert "Static" in static.render_text()

    dynamic_source = (
        b"<html><body><div id='value'></div><script>"
        b"document.querySelector('#value').textContent='rendered';</script></body></html>"
    )
    monkeypatch.setattr(
        html,
        "_playwright_render",
        lambda text: ("<html><body>rendered</body></html>", "rendered"),
    )
    dynamic = _service().parse("/app/dynamic.html", dynamic_source)
    assert dynamic.status == "complete"
    assert dynamic.metadata["dynamic_rendered"] is True
    assert "rendered" in dynamic.render_text()


def test_html_reports_missing_dynamic_renderer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(html, "_playwright_render", lambda text: None)
    monkeypatch.setattr(html, "_system_browser_render", lambda text: None)
    result = _service().parse(
        "/app/dynamic.html",
        b"<html><body><script>window.value=1</script></body></html>",
    )
    assert result.status == "partial"
    assert any("Dynamic HTML rendering unavailable" in warning for warning in result.warnings)


def test_text_encoding_detection_preserves_non_utf8_text() -> None:
    result = _service().parse("/app/legacy.csv", "café,45 kN\n".encode("cp1252"))
    assert result.status == "complete"
    assert result.metadata["encoding"] != "utf-8-sig"
    assert "café,45 kN" in result.render_text()


def test_ifc_reports_relationships_spatial_and_geometry(tmp_path: Path) -> None:
    import ifcopenshell

    model = ifcopenshell.file(schema="IFC4")
    project = model.createIfcProject()
    site = model.createIfcSite()
    model.createIfcRelAggregates(RelatingObject=project, RelatedObjects=[site])
    ifc_path = tmp_path / "model.ifc"
    model.write(str(ifc_path))

    result = _service().parse("/app/model.ifc", ifc_path.read_bytes())
    assert result.metadata["relationship_types"]["IfcRelAggregates"] == 1
    assert result.metadata["spatial_types"]["IfcSite"] == 1
    assert "geometry_types" in result.metadata


def test_dxf_reports_paperspace_blocks_and_dimensions() -> None:
    import ezdxf

    document = ezdxf.new("R2010")
    document.modelspace().add_line((0, 0), (1, 0))
    document.paperspace().add_text("sheet note")
    block = document.blocks.new("Equipment")
    block.add_line((0, 0), (1, 1))
    stream = io.StringIO()
    document.write(stream)

    result = _service().parse("/app/drawing.dxf", stream.getvalue().encode("utf-8"))
    assert result.metadata["paperspace_entity_count"] == 1
    assert result.metadata["blocks"][0]["name"] == "Equipment"
    assert "dimension_count" in result.metadata


def test_pdf_page_filter_uses_unified_parser() -> None:
    import pymupdf

    document = pymupdf.open()
    first = document.new_page()
    first.insert_text((72, 72), "first page evidence")
    second = document.new_page()
    second.insert_text((72, 72), "second page evidence")
    stream = io.BytesIO()
    document.save(stream)
    document.close()

    result = _service().parse("/app/report.pdf", stream.getvalue(), pages="2")
    assert "second page evidence" in result.render_text()
    assert "first page evidence" not in result.render_text()


def test_excel_sheet_filter_uses_unified_parser() -> None:
    from openpyxl import Workbook

    workbook = Workbook()
    workbook.active.title = "One"
    workbook.active["A1"] = "first sheet"
    second = workbook.create_sheet("Two")
    second["A1"] = "second sheet"
    stream = io.BytesIO()
    workbook.save(stream)

    result = _service().parse("/app/book.xlsx", stream.getvalue(), sheet="Two")
    assert "second sheet" in result.render_text()
    assert "first sheet" not in result.render_text()
