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

    text = "\n".join(parts)
    if not text.strip():
        raise ParserError("Excel file contains no data")
    return ExtractedDocument(text=text, file_type="xlsx")


def parse_email_body(subject: str, body: str) -> ExtractedDocument:
    if not body.strip():
        raise ParserError("Email has no body content")
    text = f"Subject: {subject}\n\n{body}".strip()
    return ExtractedDocument(text=text, file_type="email")
