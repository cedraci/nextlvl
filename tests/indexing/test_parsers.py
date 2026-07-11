import shutil
from pathlib import Path

import fitz
import pytest
from docx import Document as DocxDocument
from openpyxl import Workbook
from PIL import Image, ImageDraw

from nextlvl.indexing.parsers import (
    ParserError,
    parse_docx,
    parse_email_body,
    parse_pdf,
    parse_xlsx,
)


def test_parse_pdf_extracts_text_layer(tmp_path):
    pdf_path = tmp_path / "sample.pdf"
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Hello from a real PDF text layer")
    doc.save(pdf_path)
    doc.close()

    result = parse_pdf(pdf_path)

    assert result.file_type == "pdf"
    assert "Hello from a real PDF text layer" in result.text


def test_parse_pdf_closes_document_handle_when_extraction_raises_partway_through(tmp_path, monkeypatch):
    # Regression test for the resource-leak finding: parse_pdf must close the
    # fitz document on every exit path, not just the happy path. Without the
    # try/finally around the page loop, a failure partway through a
    # multi-page document (e.g. an OCR/extraction error) would leave the fitz
    # handle open. sync.py's _process_site_item unlinks the downloaded
    # temp file in a `finally` block immediately after the parser
    # returns/raises; on Windows an unclosed handle on that same path turns
    # that unlink into a PermissionError, masking the real parser exception.
    # A PermissionError-free unlink right after the raised exception is the
    # most direct proxy for "the handle was actually closed" available here.
    pdf_path = tmp_path / "multi_page.pdf"
    doc = fitz.open()
    page1 = doc.new_page()
    page1.insert_text((72, 72), "Page one has a real text layer")
    doc.new_page()
    doc.save(pdf_path)
    doc.close()

    original_get_text = fitz.Page.get_text
    call_count = {"n": 0}

    def flaky_get_text(self, *args, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise RuntimeError("simulated extraction failure partway through")
        return original_get_text(self, *args, **kwargs)

    monkeypatch.setattr(fitz.Page, "get_text", flaky_get_text)

    with pytest.raises(RuntimeError, match="simulated extraction failure"):
        parse_pdf(pdf_path)

    # If the fitz handle were still open, this would raise PermissionError
    # on Windows instead of succeeding.
    pdf_path.unlink()


def test_parse_pdf_raises_on_empty_document(tmp_path):
    pdf_path = tmp_path / "empty.pdf"
    doc = fitz.open()
    doc.new_page()
    doc.save(pdf_path)
    doc.close()

    with pytest.raises(ParserError, match="no extractable text"):
        parse_pdf(pdf_path)


@pytest.mark.skipif(shutil.which("tesseract") is None, reason="tesseract OCR binary not installed")
def test_parse_pdf_falls_back_to_ocr_for_scanned_page(tmp_path):
    image_path = tmp_path / "scan.png"
    image = Image.new("RGB", (400, 100), color="white")
    draw = ImageDraw.Draw(image)
    draw.text((10, 40), "Scanned page text", fill="black")
    image.save(image_path)

    pdf_path = tmp_path / "scanned.pdf"
    doc = fitz.open()
    page = doc.new_page()
    rect = fitz.Rect(0, 0, 400, 100)
    page.insert_image(rect, filename=str(image_path))
    doc.save(pdf_path)
    doc.close()

    result = parse_pdf(pdf_path)

    assert "scanned" in result.text.lower() or "text" in result.text.lower()


def test_parse_docx_extracts_paragraphs_and_tables(tmp_path):
    docx_path = tmp_path / "sample.docx"
    doc = DocxDocument()
    doc.add_paragraph("This is a Word paragraph.")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Client"
    table.rows[0].cells[1].text = "Jane Doe"
    doc.save(docx_path)

    result = parse_docx(docx_path)

    assert result.file_type == "docx"
    assert "This is a Word paragraph." in result.text
    assert "Client" in result.text and "Jane Doe" in result.text


def test_parse_docx_raises_on_empty_document(tmp_path):
    docx_path = tmp_path / "empty.docx"
    DocxDocument().save(docx_path)

    with pytest.raises(ParserError, match="no extractable text"):
        parse_docx(docx_path)


def test_parse_xlsx_extracts_sheet_rows(tmp_path):
    xlsx_path = tmp_path / "sample.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.title = "Holdings"
    ws.append(["Account", "Value"])
    ws.append(["ACC001", 19050.0])
    wb.save(xlsx_path)

    result = parse_xlsx(xlsx_path)

    assert result.file_type == "xlsx"
    assert "Holdings" in result.text
    assert "ACC001" in result.text


def test_parse_xlsx_raises_on_empty_workbook(tmp_path):
    xlsx_path = tmp_path / "empty.xlsx"
    Workbook().save(xlsx_path)

    with pytest.raises(ParserError, match="no data"):
        parse_xlsx(xlsx_path)


def test_parse_email_body_combines_subject_and_body():
    result = parse_email_body(subject="Portfolio question", body="What is my balance?")

    assert result.file_type == "email"
    assert "Portfolio question" in result.text
    assert "What is my balance?" in result.text


def test_parse_email_body_raises_on_empty_body():
    with pytest.raises(ParserError, match="no body content"):
        parse_email_body(subject="Empty", body="   ")
