from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import fitz
import pytesseract
from docx import Document as DocxDocument
from openpyxl import load_workbook
from PIL import Image


class ParserError(Exception):
    pass


@dataclass(frozen=True)
class ExtractedDocument:
    text: str
    file_type: str


def parse_pdf(path: Path) -> ExtractedDocument:
    try:
        doc = fitz.open(path)
    except Exception as exc:
        raise ParserError(f"Could not open PDF: {exc}") from exc

    # The fitz document must be closed on every exit path, not just the happy
    # path: sync.py's _process_site_item downloads content into a
    # NamedTemporaryFile and unlinks it in a `finally` block right after this
    # parser returns/raises. On Windows, an unclosed fitz handle on that same
    # path makes the unlink raise PermissionError, which then masks the real
    # parser exception (e.g. an OCR error) as it propagates up, and leaks the
    # temp file to boot.
    try:
        pages_text = []
        for page in doc:
            page_text = page.get_text().strip()
            if not page_text:
                pix = page.get_pixmap(dpi=200)
                image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
                try:
                    page_text = pytesseract.image_to_string(image).strip()
                except pytesseract.TesseractNotFoundError:
                    page_text = ""
            pages_text.append(page_text)
    finally:
        doc.close()

    text = "\n\n".join(p for p in pages_text if p)
    if not text:
        raise ParserError("PDF contains no extractable text (even after OCR)")
    return ExtractedDocument(text=text, file_type="pdf")


def parse_docx(path: Path) -> ExtractedDocument:
    try:
        doc = DocxDocument(str(path))
    except Exception as exc:
        raise ParserError(f"Could not open Word document: {exc}") from exc

    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            row_text = " | ".join(cell.text.strip() for cell in row.cells)
            if row_text.strip(" |"):
                parts.append(row_text)

    text = "\n\n".join(parts)
    if not text:
        raise ParserError("Word document contains no extractable text")
    return ExtractedDocument(text=text, file_type="docx")


def parse_xlsx(path: Path) -> ExtractedDocument:
    try:
        wb = load_workbook(path, data_only=True)
    except Exception as exc:
        raise ParserError(f"Could not open Excel file: {exc}") from exc

    # Same rationale as parse_pdf: the workbook handle must be closed on every
    # exit path so a leaked handle can't turn the temp-file unlink in
    # sync.py's _process_site_item into a Windows PermissionError that masks
    # the real parser exception.
    try:
        parts = []
        for sheet in wb.worksheets:
            sheet_rows = []
            for row in sheet.iter_rows(values_only=True):
                if any(cell is not None for cell in row):
                    row_text = " | ".join("" if c is None else str(c) for c in row)
                    sheet_rows.append(row_text)
            if sheet_rows:
                parts.append(f"Sheet: {sheet.title}")
                parts.extend(sheet_rows)
    finally:
        wb.close()

    text = "\n".join(parts)
    if not text.strip():
        raise ParserError("Excel file contains no data")
    return ExtractedDocument(text=text, file_type="xlsx")


def parse_email_body(subject: str, body: str) -> ExtractedDocument:
    if not body.strip():
        raise ParserError("Email has no body content")
    text = f"Subject: {subject}\n\n{body}".strip()
    return ExtractedDocument(text=text, file_type="email")
