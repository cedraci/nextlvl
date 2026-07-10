# Content Indexing Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build a self-hosted pipeline that syncs Outlook mailboxes and SharePoint documents into a searchable PostgreSQL index (pgvector + full-text), using Ollama for local embeddings instead of a paid AI/search subscription.

**Architecture:** Extends Phase 1's pattern (scheduled Python script, Graph API client with retry, ops alerting) with a new `src/nextlvl/indexing/` subpackage: Graph API delta sync across many mailboxes/sites, document parsers (PDF/Word/Excel/email), a chunker, an Ollama embedding client, a loader with content-hash-based skip logic, and a sync orchestrator with per-item failure isolation.

**Tech Stack:** Python 3.11+, SQLAlchemy 2.0, pgvector (Postgres extension + `pgvector` Python package), PyMuPDF + Tesseract OCR, python-docx, openpyxl, Ollama (local HTTP embedding API), httpx, tenacity.

## Global Constraints

- No paid AI/search subscription service — everything self-hosted (Azure AI Search explicitly ruled out).
- Ollama is used for embeddings only in this phase — no generative/summarization calls during indexing.
- Vector storage is `pgvector` on the existing PostgreSQL instance, combined with native `tsvector` full-text search — no new database service.
- Document parsing uses only self-hosted, open-source libraries.
- Microsoft Graph API remains the access layer for Outlook/SharePoint (no viable open-source alternative; not a cost concern — included in existing M365 licensing).
- Indexing scope: all employee mailboxes and all SharePoint sites.
- Sync uses Graph delta queries (incremental), never full re-scans, tracked per source independently.
- Each item within a sync batch is processed independently; one bad item must not block the rest of the batch or block the delta token from advancing.
- A source's delta token only advances after its entire batch has been fully resolved (success or permanently-logged failure) — delta tokens are opaque cursors and cannot be rewound.

---

### Task 1: Database schema — documents, chunks, sync state

**Files:**
- Modify: `pyproject.toml` (add `pgvector` dependency)
- Modify: `src/nextlvl/db/models.py` (append `Document`, `DocumentChunk`, `SyncState`)
- Modify: `tests/conftest.py` (switch the shared Postgres test image to one with the `vector` extension available, and create the extension before `create_all`)
- Create: `alembic/versions/0002_content_indexing_schema.py`
- Test: `tests/test_indexing_schema.py`

**Interfaces:**
- Produces: `Document`, `DocumentChunk`, `SyncState` ORM models (added to `src/nextlvl/db/models.py`, same `Base` as Phase 1's models) — later tasks import these from `nextlvl.db.models`.

- [ ] **Step 1: Add the `pgvector` dependency**

In `pyproject.toml`, add this line inside the existing `dependencies = [...]` list (alongside `sqlalchemy`, `alembic`, etc.):

```toml
  "pgvector>=0.3,<0.4",
```

- [ ] **Step 2: Switch the shared test Postgres image to one with pgvector available**

The `vector` Postgres extension is not present in the plain `postgres:16-alpine` image Phase 1's tests use. In `tests/conftest.py`, change the `postgres_container` fixture's image from `"postgres:16-alpine"` to `"pgvector/pgvector:pg16"` (the official pgvector project image — same Postgres 16, with the extension pre-installed). Keep the existing `driver="psycopg"` argument unchanged.

Then, in the `engine` fixture, run `CREATE EXTENSION IF NOT EXISTS vector` before `Base.metadata.create_all(eng)`:

```python
@pytest.fixture(scope="session")
def engine(postgres_container):
    url = postgres_container.get_connection_url()
    eng = create_engine(url, future=True)
    with eng.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
    Base.metadata.create_all(eng)
    return eng
```

`text` is already imported in this file (used by the `db_session` fixture's truncation logic) — reuse that import.

This is a shared-fixture change: run the full existing suite once after this step (`pytest -v`) to confirm Phase 1's tests still pass against the new image before continuing.

- [ ] **Step 3: Write the failing test**

`tests/test_indexing_schema.py`:
```python
from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError

from nextlvl.db.models import Document, DocumentChunk, SyncState


def test_tables_created(engine):
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {"documents", "document_chunks", "sync_state"} <= tables


def test_document_source_uniqueness_enforced(db_session):
    db_session.add(
        Document(
            source_type="email",
            source_item_id="msg-1",
            source_owner="alice@company.com",
            content_hash="hash1",
        )
    )
    db_session.commit()

    db_session.add(
        Document(
            source_type="email",
            source_item_id="msg-1",
            source_owner="alice@company.com",
            content_hash="hash2",
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_document_chunk_stores_embedding_vector(db_session):
    doc = Document(
        source_type="sharepoint_file",
        source_item_id="file-1",
        source_owner="site-1",
        content_hash="hash1",
    )
    db_session.add(doc)
    db_session.flush()

    db_session.add(
        DocumentChunk(
            document_id=doc.id,
            chunk_index=0,
            content="hello world",
            embedding=[0.1] * 1024,
        )
    )
    db_session.commit()

    stored = db_session.execute(select(DocumentChunk)).scalar_one()
    assert stored.content == "hello world"
    assert len(stored.embedding) == 1024


def test_sync_state_upsert_by_composite_key(db_session):
    db_session.add(
        SyncState(source_type="email", source_owner="alice@company.com", delta_token="tok1")
    )
    db_session.commit()

    stored = db_session.execute(select(SyncState)).scalar_one()
    assert stored.delta_token == "tok1"
    assert stored.last_status is None


def test_alembic_migration_creates_expected_tables(postgres_container):
    url = postgres_container.get_connection_url()
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    eng = create_engine(url)
    inspector = inspect(eng)
    assert {"documents", "document_chunks", "sync_state"} <= set(inspector.get_table_names())
```

- [ ] **Step 4: Run test to verify it fails**

Run: `pytest tests/test_indexing_schema.py -v`
Expected: FAIL with `ImportError: cannot import name 'Document' from 'nextlvl.db.models'`

- [ ] **Step 5: Add the models**

In `src/nextlvl/db/models.py`, add these imports to the existing import block at the top of the file:

```python
from sqlalchemy import Computed
from sqlalchemy.dialects.postgresql import TSVECTOR
from pgvector.sqlalchemy import Vector
```

Then append these three classes at the end of the file (after `IngestionRun`):

```python
class Document(Base):
    __tablename__ = "documents"
    __table_args__ = (
        UniqueConstraint("source_type", "source_item_id", name="uq_documents_source_type_item_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_type: Mapped[str] = mapped_column(String, nullable=False)
    source_item_id: Mapped[str] = mapped_column(String, nullable=False)
    source_owner: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    author: Mapped[str | None] = mapped_column(String, nullable=True)
    file_type: Mapped[str | None] = mapped_column(String, nullable=True)
    content_hash: Mapped[str] = mapped_column(String, nullable=False)
    source_modified_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    indexed_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    deleted_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DocumentChunk(Base):
    __tablename__ = "document_chunks"
    __table_args__ = (
        UniqueConstraint(
            "document_id", "chunk_index", name="uq_document_chunks_document_id_chunk_index"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    document_id: Mapped[int] = mapped_column(
        ForeignKey("documents.id", ondelete="CASCADE"), nullable=False
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(String, nullable=False)
    content_tsv: Mapped[str] = mapped_column(
        TSVECTOR, Computed("to_tsvector('english', content)", persisted=True), nullable=True
    )
    embedding: Mapped[list[float] | None] = mapped_column(Vector(1024), nullable=True)


class SyncState(Base):
    __tablename__ = "sync_state"

    source_type: Mapped[str] = mapped_column(String, primary_key=True)
    source_owner: Mapped[str] = mapped_column(String, primary_key=True)
    delta_token: Mapped[str | None] = mapped_column(String, nullable=True)
    last_run_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String, nullable=True)
```

- [ ] **Step 6: Write the Alembic migration**

`alembic/versions/0002_content_indexing_schema.py`:
```python
"""content indexing schema

Revision ID: 0002
Revises: 0001
Create Date: 2026-07-10
"""
from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.execute(
        """
        CREATE TABLE documents (
          id                 serial PRIMARY KEY,
          source_type        text NOT NULL,
          source_item_id     text NOT NULL,
          source_owner       text NOT NULL,
          title              text,
          author             text,
          file_type          text,
          content_hash       text NOT NULL,
          source_modified_at timestamptz,
          indexed_at         timestamptz NOT NULL DEFAULT now(),
          deleted_at         timestamptz,
          UNIQUE (source_type, source_item_id)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE document_chunks (
          id             bigserial PRIMARY KEY,
          document_id    int NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
          chunk_index    int NOT NULL,
          content        text NOT NULL,
          content_tsv    tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED,
          embedding      vector(1024),
          UNIQUE (document_id, chunk_index)
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_document_chunks_embedding ON document_chunks "
        "USING hnsw (embedding vector_cosine_ops)"
    )
    op.execute(
        "CREATE INDEX ix_document_chunks_content_tsv ON document_chunks USING gin (content_tsv)"
    )

    op.execute(
        """
        CREATE TABLE sync_state (
          source_type    text NOT NULL,
          source_owner   text NOT NULL,
          delta_token    text,
          last_run_at    timestamptz,
          last_status    text,
          PRIMARY KEY (source_type, source_owner)
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE sync_state")
    op.execute("DROP TABLE document_chunks")
    op.execute("DROP TABLE documents")
```

- [ ] **Step 7: Run test to verify it passes**

Run: `pytest tests/test_indexing_schema.py -v`
Expected: PASS (5 passed)

- [ ] **Step 8: Run the full suite to confirm no regression**

Run: `pytest -v`
Expected: all tests pass (Phase 1's 35 plus this task's 5 new ones = 40 passed)

- [ ] **Step 9: Commit**

```bash
git add pyproject.toml src/nextlvl/db/models.py tests/conftest.py alembic/versions/0002_content_indexing_schema.py tests/test_indexing_schema.py
git commit -m "feat: add documents/document_chunks/sync_state schema with pgvector"
```

---

### Task 2: Document parsers

**Files:**
- Create: `src/nextlvl/indexing/__init__.py`
- Create: `src/nextlvl/indexing/parsers.py`
- Test: `tests/indexing/__init__.py`
- Test: `tests/indexing/test_parsers.py`

**Interfaces:**
- Produces: `ExtractedDocument` (frozen dataclass: `text: str, file_type: str`), `ParserError(Exception)`, `parse_pdf(path: Path) -> ExtractedDocument`, `parse_docx(path: Path) -> ExtractedDocument`, `parse_xlsx(path: Path) -> ExtractedDocument`, `parse_email_body(subject: str, body: str) -> ExtractedDocument`.

**Environment note:** the OCR fallback path requires the `tesseract` OCR binary installed on the machine (a system package, not a pip package — e.g. `choco install tesseract` on Windows, `apt install tesseract-ocr` on Linux). The test for this path skips automatically if `tesseract` isn't found, so this task is completable without it, but OCR won't actually work in production without it installed.

- [ ] **Step 1: Add new dependencies**

In `pyproject.toml`, add these lines inside `dependencies = [...]`:

```toml
  "pymupdf>=1.24,<2.0",
  "pytesseract>=0.3,<0.4",
  "pillow>=10.0,<11.0",
  "python-docx>=1.1,<2.0",
```

- [ ] **Step 2: Write the failing tests**

`src/nextlvl/indexing/__init__.py`: (empty file)

`tests/indexing/__init__.py`: (empty file)

`tests/indexing/test_parsers.py`:
```python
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
```

- [ ] **Step 3: Run tests to verify they fail**

Run: `pytest tests/indexing/test_parsers.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.indexing.parsers'`

- [ ] **Step 4: Write the implementation**

`src/nextlvl/indexing/parsers.py`:
```python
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
            page_text = pytesseract.image_to_string(image).strip()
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
        parts.append(f"Sheet: {sheet.title}")
        for row in sheet.iter_rows(values_only=True):
            if any(cell is not None for cell in row):
                row_text = " | ".join("" if c is None else str(c) for c in row)
                parts.append(row_text)

    text = "\n".join(parts)
    if not text.strip():
        raise ParserError("Excel file contains no data")
    return ExtractedDocument(text=text, file_type="xlsx")


def parse_email_body(subject: str, body: str) -> ExtractedDocument:
    if not body.strip():
        raise ParserError("Email has no body content")
    text = f"Subject: {subject}\n\n{body}".strip()
    return ExtractedDocument(text=text, file_type="email")
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/indexing/test_parsers.py -v`
Expected: PASS (8 passed, or 7 passed 1 skipped if tesseract is not installed)

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml src/nextlvl/indexing/__init__.py src/nextlvl/indexing/parsers.py tests/indexing/__init__.py tests/indexing/test_parsers.py
git commit -m "feat: add PDF/Word/Excel/email content parsers"
```

---

### Task 3: Chunker

**Files:**
- Create: `src/nextlvl/indexing/chunker.py`
- Test: `tests/indexing/test_chunker.py`

**Interfaces:**
- Produces: `Chunk` (frozen dataclass: `index: int, content: str`), `chunk_text(text: str, *, chunk_size: int = 1000, overlap: int = 150) -> list[Chunk]`.

- [ ] **Step 1: Write the failing tests**

`tests/indexing/test_chunker.py`:
```python
from nextlvl.indexing.chunker import chunk_text


def test_chunk_text_returns_single_chunk_for_short_text():
    chunks = chunk_text("Hello world.", chunk_size=1000, overlap=150)

    assert len(chunks) == 1
    assert chunks[0].index == 0
    assert chunks[0].content == "Hello world."


def test_chunk_text_returns_empty_list_for_blank_text():
    assert chunk_text("   ") == []


def test_chunk_text_splits_on_paragraph_boundaries_when_exceeding_chunk_size():
    text = "\n\n".join(
        ["Paragraph one is here.", "Paragraph two is here.", "Paragraph three is here."]
    )

    chunks = chunk_text(text, chunk_size=40, overlap=0)

    assert len(chunks) > 1
    combined = " ".join(c.content for c in chunks)
    assert "Paragraph one" in combined
    assert "Paragraph two" in combined
    assert "Paragraph three" in combined


def test_chunk_text_includes_overlap_between_consecutive_chunks():
    text = "\n\n".join(["A" * 30, "B" * 30, "C" * 30])

    chunks = chunk_text(text, chunk_size=35, overlap=10)

    assert len(chunks) >= 2
    tail = chunks[0].content[-10:]
    assert chunks[1].content.startswith(tail)


def test_chunk_text_hard_splits_a_single_paragraph_longer_than_chunk_size():
    text = "X" * 100

    chunks = chunk_text(text, chunk_size=40, overlap=10)

    assert len(chunks) > 1
    for c in chunks:
        assert len(c.content) <= 40
    assert "".join(c.content[:30] for c in chunks).count("X") > 0


def test_chunk_text_indexes_are_sequential_from_zero():
    text = "\n\n".join(["Para one.", "Para two.", "Para three."])

    chunks = chunk_text(text, chunk_size=15, overlap=0)

    assert [c.index for c in chunks] == list(range(len(chunks)))
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/indexing/test_chunker.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.indexing.chunker'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/indexing/chunker.py`:
```python
from __future__ import annotations

from dataclasses import dataclass

DEFAULT_CHUNK_SIZE = 1000
DEFAULT_OVERLAP = 150


@dataclass(frozen=True)
class Chunk:
    index: int
    content: str


def chunk_text(
    text: str, *, chunk_size: int = DEFAULT_CHUNK_SIZE, overlap: int = DEFAULT_OVERLAP
) -> list[Chunk]:
    if not text.strip():
        return []

    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]

    chunks: list[str] = []
    current = ""
    for para in paragraphs:
        candidate = f"{current}\n\n{para}" if current else para

        if len(candidate) <= chunk_size:
            current = candidate
            continue

        if current:
            chunks.append(current)
            overlap_text = current[-overlap:] if overlap > 0 else ""
            current = f"{overlap_text}\n\n{para}".strip() if overlap_text else para
        else:
            step = max(chunk_size - overlap, 1)
            for start in range(0, len(para), step):
                chunks.append(para[start : start + chunk_size])
            current = ""

    if current:
        chunks.append(current)

    return [Chunk(index=i, content=c) for i, c in enumerate(chunks)]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/indexing/test_chunker.py -v`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/indexing/chunker.py tests/indexing/test_chunker.py
git commit -m "feat: add paragraph-aware text chunker with overlap"
```

---

### Task 4: Ollama embedding client

**Files:**
- Create: `src/nextlvl/indexing/embedder.py`
- Test: `tests/indexing/test_embedder.py`

**Interfaces:**
- Produces: `EmbeddingError(Exception)`, `OllamaEmbedder(model: str, *, base_url: str = "http://localhost:11434", http_client: httpx.Client | None = None)` with `.embed_batch(texts: list[str]) -> list[list[float]]`.

**Note:** this task's tests use a mocked `httpx.MockTransport` — they do not require a running Ollama instance or a GPU. Connecting to a real Ollama server is a manual/production concern documented in the README (Task 8), not a test dependency.

- [ ] **Step 1: Write the failing tests**

`tests/indexing/test_embedder.py`:
```python
import json

import httpx
import pytest

from nextlvl.indexing.embedder import EmbeddingError, OllamaEmbedder


def _embedder_with_transport(transport: httpx.MockTransport) -> OllamaEmbedder:
    http_client = httpx.Client(base_url="http://localhost:11434", transport=transport)
    return OllamaEmbedder(model="mxbai-embed-large", http_client=http_client)


def test_embed_batch_returns_vectors_for_each_text():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured["body"] = body
        return httpx.Response(
            200,
            json={"embeddings": [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]},
        )

    embedder = _embedder_with_transport(httpx.MockTransport(handler))
    result = embedder.embed_batch(["hello", "world"])

    assert result == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    assert captured["body"]["model"] == "mxbai-embed-large"
    assert captured["body"]["input"] == ["hello", "world"]


def test_embed_batch_returns_empty_list_for_empty_input():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(200, json={"embeddings": []})

    embedder = _embedder_with_transport(httpx.MockTransport(handler))
    result = embedder.embed_batch([])

    assert result == []
    assert call_count["n"] == 0


def test_embed_batch_raises_on_mismatched_embedding_count():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})

    embedder = _embedder_with_transport(httpx.MockTransport(handler))

    with pytest.raises(EmbeddingError, match="1 embeddings for 2 inputs"):
        embedder.embed_batch(["hello", "world"])


def test_embed_batch_retries_on_transient_5xx():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] < 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})

    embedder = _embedder_with_transport(httpx.MockTransport(handler))
    result = embedder.embed_batch(["hello"])

    assert result == [[0.1, 0.2]]
    assert call_count["n"] == 2


def test_embed_batch_raises_after_exhausting_retries():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    embedder = _embedder_with_transport(httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        embedder.embed_batch(["hello"])
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/indexing/test_embedder.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.indexing.embedder'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/indexing/embedder.py`:
```python
from __future__ import annotations

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


class EmbeddingError(Exception):
    pass


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


embed_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=5),
    reraise=True,
)


class OllamaEmbedder:
    def __init__(
        self,
        model: str,
        *,
        base_url: str = "http://localhost:11434",
        http_client: httpx.Client | None = None,
    ) -> None:
        self._model = model
        self._http = http_client or httpx.Client(base_url=base_url, timeout=60.0)

    @embed_retry
    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        response = self._http.post("/api/embed", json={"model": self._model, "input": texts})
        response.raise_for_status()

        embeddings = response.json().get("embeddings")
        if embeddings is None or len(embeddings) != len(texts):
            got = len(embeddings) if embeddings is not None else 0
            raise EmbeddingError(f"Ollama returned {got} embeddings for {len(texts)} inputs")
        return embeddings
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/indexing/test_embedder.py -v`
Expected: PASS (5 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/indexing/embedder.py tests/indexing/test_embedder.py
git commit -m "feat: add Ollama embedding client with retry-on-5xx"
```

---

### Task 5: Graph API delta client (mailboxes + SharePoint)

**Files:**
- Create: `src/nextlvl/indexing/graph_delta_client.py`
- Test: `tests/indexing/test_graph_delta_client.py`

**Interfaces:**
- Produces: `DeltaItem` (frozen dataclass: `item_id: str, deleted: bool, raw: dict`), `GraphDeltaAuthError(Exception)`, `GraphDeltaClient(tenant_id, client_id, client_secret, *, http_client=None)` with methods `.list_mail_users() -> list[str]`, `.list_sharepoint_sites() -> list[str]`, `.sync_mailbox_messages(mailbox: str, delta_token: str | None) -> tuple[list[DeltaItem], str]`, `.sync_site_drive_items(site_id: str, delta_token: str | None) -> tuple[list[DeltaItem], str]`, `.download_message(mailbox: str, message_id: str) -> tuple[str, str]` (returns `subject, body`), `.download_drive_item_content(site_id: str, item_id: str) -> bytes`.

**Note on msal test mocking:** Phase 1's `tests/test_graph_client.py` already discovered and solved a real quirk — `msal.ConfidentialClientApplication.__init__` performs a live "tenant discovery" HTTP call independent of `acquire_token_for_client`, which will make these tests try to hit the real network unless also mocked. Before writing this task's `mock_token` fixture, **open `tests/test_graph_client.py` and copy its exact `mock_token` fixture** (including the `msal.authority.tenant_discovery` monkeypatch) rather than re-deriving it — that fixture is already verified working against msal's actual internals.

- [ ] **Step 1: Write the failing tests**

`tests/indexing/test_graph_delta_client.py`:
```python
import httpx
import pytest

from nextlvl.indexing.graph_delta_client import DeltaItem, GraphDeltaAuthError, GraphDeltaClient


@pytest.fixture()
def mock_token(monkeypatch):
    # Copy the exact fixture body from tests/test_graph_client.py (Phase 1) here —
    # it mocks both msal.ConfidentialClientApplication.acquire_token_for_client and
    # msal.authority.tenant_discovery, verified working against msal's real internals.
    monkeypatch.setattr(
        "msal.ConfidentialClientApplication.acquire_token_for_client",
        lambda self, scopes: {"access_token": "fake-token"},
    )


def _client_with_transport(transport: httpx.MockTransport) -> GraphDeltaClient:
    http_client = httpx.Client(base_url="https://graph.microsoft.com/v1.0", transport=transport)
    return GraphDeltaClient(tenant_id="t", client_id="c", client_secret="s", http_client=http_client)


def test_list_mail_users_filters_out_users_without_mail(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"value": [{"mail": "alice@company.com"}, {"mail": None}, {"mail": "bob@company.com"}]},
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.list_mail_users()

    assert result == ["alice@company.com", "bob@company.com"]


def test_list_sharepoint_sites_returns_site_ids(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": [{"id": "site-1"}, {"id": "site-2"}]})

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.list_sharepoint_sites()

    assert result == ["site-1", "site-2"]


def test_sync_mailbox_messages_paginates_and_returns_delta_link(mock_token):
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "value": [{"id": "msg-1"}],
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/users/alice@company.com/mailFolders/inbox/messages/delta?page=2",
                },
            )
        return httpx.Response(
            200,
            json={
                "value": [{"id": "msg-2", "@removed": {"reason": "deleted"}}],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/users/alice@company.com/mailFolders/inbox/messages/delta?token=abc",
            },
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    items, new_token = client.sync_mailbox_messages("alice@company.com", delta_token=None)

    assert call_count["n"] == 2
    assert [i.item_id for i in items] == ["msg-1", "msg-2"]
    assert items[0].deleted is False
    assert items[1].deleted is True
    assert new_token == (
        "https://graph.microsoft.com/v1.0/users/alice@company.com/mailFolders/inbox/messages/delta?token=abc"
    )


def test_sync_mailbox_messages_resumes_from_stored_delta_token(mock_token):
    requested_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(
            200, json={"value": [], "@odata.deltaLink": "https://graph.microsoft.com/v1.0/next-token"}
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    stored_token = (
        "https://graph.microsoft.com/v1.0/users/alice@company.com/mailFolders/inbox/messages/delta?token=old"
    )
    client.sync_mailbox_messages("alice@company.com", delta_token=stored_token)

    assert requested_urls == [stored_token]


def test_sync_site_drive_items_returns_items(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": [{"id": "file-1"}],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/sites/site-1/drive/root/delta?token=xyz",
            },
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    items, new_token = client.sync_site_drive_items("site-1", delta_token=None)

    assert [i.item_id for i in items] == ["file-1"]
    assert new_token.endswith("token=xyz")


def test_download_message_returns_subject_and_body(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"subject": "Portfolio question", "body": {"content": "What's my balance?"}}
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    subject, body = client.download_message("alice@company.com", "msg-1")

    assert subject == "Portfolio question"
    assert body == "What's my balance?"


def test_download_drive_item_content_returns_raw_bytes(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"%PDF-1.4 fake pdf bytes")

    client = _client_with_transport(httpx.MockTransport(handler))
    content = client.download_drive_item_content("site-1", "file-1")

    assert content == b"%PDF-1.4 fake pdf bytes"


def test_get_token_raises_graph_delta_auth_error_on_failure(monkeypatch):
    monkeypatch.setattr(
        "msal.ConfidentialClientApplication.acquire_token_for_client",
        lambda self, scopes: {"error": "invalid_client", "error_description": "bad secret"},
    )
    client = _client_with_transport(httpx.MockTransport(lambda r: httpx.Response(200, json={"value": []})))

    with pytest.raises(GraphDeltaAuthError, match="bad secret"):
        client.list_mail_users()


def test_delta_sync_retries_on_transient_5xx(mock_token):
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] < 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"value": [], "@odata.deltaLink": "https://graph.microsoft.com/v1.0/tok"})

    client = _client_with_transport(httpx.MockTransport(handler))
    items, token = client.sync_mailbox_messages("alice@company.com", delta_token=None)

    assert items == []
    assert call_count["n"] == 2
```

(As noted above, replace the `mock_token` fixture body with the exact one copied from `tests/test_graph_client.py`, and apply the same `tenant_discovery` monkeypatch inline in `test_get_token_raises_graph_delta_auth_error_on_failure` too, following that same test's precedent in the Phase 1 file.)

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/indexing/test_graph_delta_client.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.indexing.graph_delta_client'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/indexing/graph_delta_client.py`:
```python
from __future__ import annotations

from dataclasses import dataclass

import httpx
import msal
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = ["https://graph.microsoft.com/.default"]


class GraphDeltaAuthError(Exception):
    pass


@dataclass(frozen=True)
class DeltaItem:
    item_id: str
    deleted: bool
    raw: dict


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


graph_delta_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=5),
    reraise=True,
)


class GraphDeltaClient:
    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._http = http_client or httpx.Client(base_url=GRAPH_BASE_URL, timeout=30.0)
        self._msal_app = msal.ConfidentialClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            client_credential=client_secret,
        )

    def _get_token(self) -> str:
        result = self._msal_app.acquire_token_for_client(scopes=GRAPH_SCOPE)
        if "access_token" not in result:
            raise GraphDeltaAuthError(
                f"Failed to acquire Graph token: {result.get('error_description', result)}"
            )
        return result["access_token"]

    @graph_delta_retry
    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self._get_token()}"
        response = self._http.request(method, url, headers=headers, **kwargs)
        response.raise_for_status()
        return response

    def _delta_paginate(self, start_url: str) -> tuple[list[DeltaItem], str]:
        items: list[DeltaItem] = []
        url: str | None = start_url
        new_delta_token = ""

        while url:
            response = self._request("GET", url)
            payload = response.json()
            for raw in payload.get("value", []):
                items.append(DeltaItem(item_id=raw["id"], deleted="@removed" in raw, raw=raw))

            if "@odata.nextLink" in payload:
                url = payload["@odata.nextLink"]
            elif "@odata.deltaLink" in payload:
                new_delta_token = payload["@odata.deltaLink"]
                url = None
            else:
                url = None

        return items, new_delta_token

    def list_mail_users(self) -> list[str]:
        response = self._request(
            "GET", "/users", params={"$select": "mail", "$filter": "mail ne null"}
        )
        return [u["mail"] for u in response.json().get("value", []) if u.get("mail")]

    def list_sharepoint_sites(self) -> list[str]:
        response = self._request("GET", "/sites", params={"search": "*"})
        return [s["id"] for s in response.json().get("value", [])]

    def sync_mailbox_messages(
        self, mailbox: str, delta_token: str | None
    ) -> tuple[list[DeltaItem], str]:
        start_url = delta_token or f"/users/{mailbox}/mailFolders/inbox/messages/delta"
        return self._delta_paginate(start_url)

    def sync_site_drive_items(
        self, site_id: str, delta_token: str | None
    ) -> tuple[list[DeltaItem], str]:
        start_url = delta_token or f"/sites/{site_id}/drive/root/delta"
        return self._delta_paginate(start_url)

    def download_message(self, mailbox: str, message_id: str) -> tuple[str, str]:
        response = self._request(
            "GET", f"/users/{mailbox}/messages/{message_id}", params={"$select": "subject,body"}
        )
        payload = response.json()
        return payload.get("subject", ""), payload.get("body", {}).get("content", "")

    def download_drive_item_content(self, site_id: str, item_id: str) -> bytes:
        response = self._request("GET", f"/sites/{site_id}/drive/items/{item_id}/content")
        return response.content
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/indexing/test_graph_delta_client.py -v`
Expected: PASS (9 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/indexing/graph_delta_client.py tests/indexing/test_graph_delta_client.py
git commit -m "feat: add Graph API delta client for mailboxes and SharePoint sites"
```

---

### Task 6: Indexing loader

**Files:**
- Create: `src/nextlvl/indexing/loader.py`
- Test: `tests/indexing/test_loader.py`

**Interfaces:**
- Consumes: `Chunk` (Task 3); `Document`, `DocumentChunk`, `SyncState` (Task 1, from `nextlvl.db.models`).
- Produces: `get_sync_state(session, source_type, source_owner) -> SyncState | None`, `update_sync_state(session, *, source_type, source_owner, delta_token, status) -> None`, `get_existing_content_hash(session, source_type, source_item_id) -> str | None`, `upsert_document(session, *, source_type, source_item_id, source_owner, title, author, file_type, content_hash, chunks: list[Chunk], embeddings: list[list[float]], max_attempts=3) -> int` (returns document id), `soft_delete_document(session, source_type, source_item_id) -> None`.

- [ ] **Step 1: Write the failing tests**

`tests/indexing/test_loader.py`:
```python
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from nextlvl.db.models import Document, DocumentChunk, SyncState
from nextlvl.indexing.chunker import Chunk
from nextlvl.indexing.loader import (
    get_existing_content_hash,
    get_sync_state,
    soft_delete_document,
    update_sync_state,
    upsert_document,
)


class _FlakyCommitSession:
    def __init__(self, real_session, fail_times: int):
        self._real = real_session
        self._fail_times = fail_times
        self._commit_calls = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def commit(self):
        self._commit_calls += 1
        if self._commit_calls <= self._fail_times:
            raise OperationalError("commit", {}, Exception("connection dropped"))
        self._real.commit()


def test_upsert_document_creates_document_and_chunks(db_session):
    doc_id = upsert_document(
        db_session,
        source_type="sharepoint_file",
        source_item_id="file-1",
        source_owner="site-1",
        title="Mandate.docx",
        author="Jane Doe",
        file_type="docx",
        content_hash="hash1",
        chunks=[Chunk(index=0, content="chunk one"), Chunk(index=1, content="chunk two")],
        embeddings=[[0.1] * 1024, [0.2] * 1024],
    )

    doc = db_session.get(Document, doc_id)
    assert doc.title == "Mandate.docx"
    chunks = (
        db_session.execute(
            select(DocumentChunk)
            .where(DocumentChunk.document_id == doc_id)
            .order_by(DocumentChunk.chunk_index)
        )
        .scalars()
        .all()
    )
    assert [c.content for c in chunks] == ["chunk one", "chunk two"]


def test_upsert_document_replaces_chunks_on_reindex(db_session):
    kwargs = dict(
        source_type="sharepoint_file",
        source_item_id="file-1",
        source_owner="site-1",
        title="Mandate.docx",
        author="Jane Doe",
        file_type="docx",
    )
    doc_id = upsert_document(
        db_session,
        **kwargs,
        content_hash="hash1",
        chunks=[Chunk(index=0, content="old chunk")],
        embeddings=[[0.1] * 1024],
    )
    doc_id_2 = upsert_document(
        db_session,
        **kwargs,
        content_hash="hash2",
        chunks=[Chunk(index=0, content="new chunk")],
        embeddings=[[0.2] * 1024],
    )

    assert doc_id == doc_id_2
    chunks = db_session.execute(
        select(DocumentChunk).where(DocumentChunk.document_id == doc_id)
    ).scalars().all()
    assert len(chunks) == 1
    assert chunks[0].content == "new chunk"


def test_get_existing_content_hash_returns_none_when_absent(db_session):
    assert get_existing_content_hash(db_session, "email", "msg-1") is None


def test_get_existing_content_hash_returns_stored_hash(db_session):
    upsert_document(
        db_session,
        source_type="email",
        source_item_id="msg-1",
        source_owner="alice@company.com",
        title="Subject",
        author="alice@company.com",
        file_type="email",
        content_hash="hash1",
        chunks=[Chunk(index=0, content="body")],
        embeddings=[[0.1] * 1024],
    )

    assert get_existing_content_hash(db_session, "email", "msg-1") == "hash1"


def test_soft_delete_document_sets_deleted_at(db_session):
    upsert_document(
        db_session,
        source_type="email",
        source_item_id="msg-1",
        source_owner="alice@company.com",
        title="Subject",
        author="alice@company.com",
        file_type="email",
        content_hash="hash1",
        chunks=[Chunk(index=0, content="body")],
        embeddings=[[0.1] * 1024],
    )

    soft_delete_document(db_session, "email", "msg-1")

    doc = db_session.execute(
        select(Document).where(Document.source_type == "email", Document.source_item_id == "msg-1")
    ).scalar_one()
    assert doc.deleted_at is not None


def test_sync_state_roundtrip(db_session):
    assert get_sync_state(db_session, "email", "alice@company.com") is None

    update_sync_state(
        db_session,
        source_type="email",
        source_owner="alice@company.com",
        delta_token="tok1",
        status="success",
    )

    state = get_sync_state(db_session, "email", "alice@company.com")
    assert state.delta_token == "tok1"
    assert state.last_status == "success"


def test_sync_state_upsert_updates_existing_row(db_session):
    update_sync_state(
        db_session,
        source_type="email",
        source_owner="alice@company.com",
        delta_token="tok1",
        status="success",
    )
    update_sync_state(
        db_session,
        source_type="email",
        source_owner="alice@company.com",
        delta_token="tok2",
        status="success",
    )

    rows = db_session.execute(select(SyncState)).scalars().all()
    assert len(rows) == 1
    assert rows[0].delta_token == "tok2"


def test_upsert_document_retries_on_operational_error(db_session):
    flaky = _FlakyCommitSession(db_session, fail_times=1)

    doc_id = upsert_document(
        flaky,
        source_type="email",
        source_item_id="msg-1",
        source_owner="alice@company.com",
        title="Subject",
        author="alice@company.com",
        file_type="email",
        content_hash="hash1",
        chunks=[Chunk(index=0, content="body")],
        embeddings=[[0.1] * 1024],
    )

    doc = db_session.get(Document, doc_id)
    assert doc is not None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/indexing/test_loader.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.indexing.loader'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/indexing/loader.py`:
```python
from __future__ import annotations

import time
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from nextlvl.db.models import Document, DocumentChunk, SyncState
from nextlvl.indexing.chunker import Chunk


def get_sync_state(session: Session, source_type: str, source_owner: str) -> SyncState | None:
    stmt = select(SyncState).where(
        SyncState.source_type == source_type, SyncState.source_owner == source_owner
    )
    return session.execute(stmt).scalar_one_or_none()


def update_sync_state(
    session: Session, *, source_type: str, source_owner: str, delta_token: str, status: str
) -> None:
    stmt = (
        pg_insert(SyncState)
        .values(
            source_type=source_type,
            source_owner=source_owner,
            delta_token=delta_token,
            last_run_at=func.now(),
            last_status=status,
        )
        .on_conflict_do_update(
            index_elements=[SyncState.source_type, SyncState.source_owner],
            set_={"delta_token": delta_token, "last_run_at": func.now(), "last_status": status},
        )
    )
    session.execute(stmt)
    session.commit()


def get_existing_content_hash(
    session: Session, source_type: str, source_item_id: str
) -> str | None:
    stmt = select(Document.content_hash).where(
        Document.source_type == source_type, Document.source_item_id == source_item_id
    )
    return session.execute(stmt).scalar_one_or_none()


def _do_upsert_document(
    session: Session,
    *,
    source_type: str,
    source_item_id: str,
    source_owner: str,
    title: str | None,
    author: str | None,
    file_type: str,
    content_hash: str,
    chunks: list[Chunk],
    embeddings: list[list[float]],
) -> int:
    document_id = session.execute(
        pg_insert(Document)
        .values(
            source_type=source_type,
            source_item_id=source_item_id,
            source_owner=source_owner,
            title=title,
            author=author,
            file_type=file_type,
            content_hash=content_hash,
            deleted_at=None,
        )
        .on_conflict_do_update(
            index_elements=[Document.source_type, Document.source_item_id],
            set_={
                "source_owner": source_owner,
                "title": title,
                "author": author,
                "file_type": file_type,
                "content_hash": content_hash,
                "deleted_at": None,
            },
        )
        .returning(Document.id)
    ).scalar_one()

    session.execute(
        DocumentChunk.__table__.delete().where(DocumentChunk.document_id == document_id)
    )

    for chunk, embedding in zip(chunks, embeddings):
        session.execute(
            pg_insert(DocumentChunk).values(
                document_id=document_id,
                chunk_index=chunk.index,
                content=chunk.content,
                embedding=embedding,
            )
        )

    session.commit()
    return document_id


def upsert_document(
    session: Session,
    *,
    source_type: str,
    source_item_id: str,
    source_owner: str,
    title: str | None,
    author: str | None,
    file_type: str,
    content_hash: str,
    chunks: list[Chunk],
    embeddings: list[list[float]],
    max_attempts: int = 3,
) -> int:
    delay = 0.1
    for attempt in range(1, max_attempts + 1):
        try:
            return _do_upsert_document(
                session,
                source_type=source_type,
                source_item_id=source_item_id,
                source_owner=source_owner,
                title=title,
                author=author,
                file_type=file_type,
                content_hash=content_hash,
                chunks=chunks,
                embeddings=embeddings,
            )
        except OperationalError:
            session.rollback()
            if attempt == max_attempts:
                raise
            time.sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")


def soft_delete_document(session: Session, source_type: str, source_item_id: str) -> None:
    stmt = select(Document).where(
        Document.source_type == source_type, Document.source_item_id == source_item_id
    )
    doc = session.execute(stmt).scalar_one_or_none()
    if doc is not None:
        doc.deleted_at = datetime.now(timezone.utc)
        session.commit()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/indexing/test_loader.py -v`
Expected: PASS (8 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/indexing/loader.py tests/indexing/test_loader.py
git commit -m "feat: add indexing loader with content-hash skip and sync-state tracking"
```

---

### Task 7: Sync orchestrator

**Files:**
- Create: `src/nextlvl/indexing/sync.py`
- Test: `tests/indexing/test_sync.py`

**Interfaces:**
- Consumes: `chunk_text` (Task 3); `OllamaEmbedder` (Task 4); `DeltaItem`, `GraphDeltaClient` (Task 5); `get_existing_content_hash`, `get_sync_state`, `soft_delete_document`, `update_sync_state`, `upsert_document` (Task 6); `parse_docx`, `parse_email_body`, `parse_pdf`, `parse_xlsx` (Task 2); `GraphClient` from Phase 1's `nextlvl.graph_client` — reused **only** for its existing `.send_mail(*, to, subject, body)` method (ops alerting), not duplicated. This orchestrator does not construct a real `GraphClient`/`GraphDeltaClient`/`OllamaEmbedder` itself — those are passed in by the caller (Task 8's CLI), so this module has no direct HTTP dependency of its own and its tests use plain fake objects instead of `httpx.MockTransport`.
- Produces: `sync_mailbox(session, delta_client, embedder, alert_client, ops_alert_email, mailbox: str) -> None`, `sync_site(session, delta_client, embedder, alert_client, ops_alert_email, site_id: str) -> None`, `run_full_sync(session, delta_client, embedder, alert_client, ops_alert_email) -> None`.

- [ ] **Step 1: Write the failing tests**

`tests/indexing/test_sync.py`:
```python
import hashlib

from sqlalchemy import select

from nextlvl.db.models import Document
from nextlvl.indexing.chunker import Chunk
from nextlvl.indexing.graph_delta_client import DeltaItem
from nextlvl.indexing.loader import get_sync_state, upsert_document
from nextlvl.indexing.sync import run_full_sync, sync_mailbox, sync_site


class _FakeDeltaClient:
    def __init__(self, **kwargs):
        self.mailbox_items = kwargs.get("mailbox_items", [])
        self.mailbox_new_token = kwargs.get("mailbox_new_token", "tok-mail")
        self.site_items = kwargs.get("site_items", [])
        self.site_new_token = kwargs.get("site_new_token", "tok-site")
        self.messages = kwargs.get("messages", {})
        self.drive_files = kwargs.get("drive_files", {})
        self.mail_users = kwargs.get("mail_users", [])
        self.sites = kwargs.get("sites", [])

    def list_mail_users(self):
        return self.mail_users

    def list_sharepoint_sites(self):
        return self.sites

    def sync_mailbox_messages(self, mailbox, delta_token):
        return self.mailbox_items, self.mailbox_new_token

    def sync_site_drive_items(self, site_id, delta_token):
        return self.site_items, self.site_new_token

    def download_message(self, mailbox, message_id):
        return self.messages[message_id]

    def download_drive_item_content(self, site_id, item_id):
        return self.drive_files[item_id]


class _BrokenDeltaClient(_FakeDeltaClient):
    def download_message(self, mailbox, message_id):
        raise RuntimeError("Graph API exploded")


class _FakeAlertClient:
    def __init__(self):
        self.sent = []

    def send_mail(self, *, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})


class _FakeEmbedder:
    def __init__(self):
        self.call_count = 0

    def embed_batch(self, texts):
        self.call_count += 1
        return [[0.1] * 1024 for _ in texts]


def test_sync_mailbox_indexes_new_message(db_session):
    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Portfolio question", "What is my balance?")},
    )

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com"
    )

    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-1")).scalar_one()
    assert doc.title == "Portfolio question"


def test_sync_mailbox_soft_deletes_removed_message(db_session):
    upsert_document(
        db_session,
        source_type="email",
        source_item_id="msg-1",
        source_owner="alice@company.com",
        title="Old subject",
        author="alice@company.com",
        file_type="email",
        content_hash="hash1",
        chunks=[Chunk(index=0, content="body")],
        embeddings=[[0.1] * 1024],
    )
    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=True, raw={"@removed": {}})]
    )

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com"
    )

    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-1")).scalar_one()
    assert doc.deleted_at is not None


def test_sync_mailbox_skips_unchanged_content(db_session):
    text = "Subject: Portfolio question\n\nSame body"
    upsert_document(
        db_session,
        source_type="email",
        source_item_id="msg-1",
        source_owner="alice@company.com",
        title="Portfolio question",
        author="alice@company.com",
        file_type="email",
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        chunks=[Chunk(index=0, content="body")],
        embeddings=[[0.1] * 1024],
    )
    embedder = _FakeEmbedder()
    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Portfolio question", "Same body")},
    )

    sync_mailbox(db_session, delta_client, embedder, _FakeAlertClient(), "ops@company.com", "alice@company.com")

    assert embedder.call_count == 0


def test_sync_mailbox_alerts_and_continues_on_item_failure(db_session):
    delta_client = _BrokenDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})]
    )
    alert_client = _FakeAlertClient()

    sync_mailbox(db_session, delta_client, _FakeEmbedder(), alert_client, "ops@company.com", "alice@company.com")

    assert len(alert_client.sent) == 1
    assert "msg-1" in alert_client.sent[0]["subject"]


def test_sync_mailbox_advances_delta_token_after_batch(db_session):
    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Subject", "Body")},
        mailbox_new_token="new-token-123",
    )

    sync_mailbox(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com")

    state = get_sync_state(db_session, "email", "alice@company.com")
    assert state.delta_token == "new-token-123"


def test_sync_site_indexes_new_docx_file(db_session, tmp_path):
    from docx import Document as DocxDocument

    docx_path = tmp_path / "mandate.docx"
    doc = DocxDocument()
    doc.add_paragraph("This mandate governs the account.")
    doc.save(docx_path)
    file_bytes = docx_path.read_bytes()

    delta_client = _FakeDeltaClient(
        site_items=[DeltaItem(item_id="file-1", deleted=False, raw={"name": "mandate.docx"})],
        drive_files={"file-1": file_bytes},
    )

    sync_site(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "site-1")

    stored = db_session.execute(select(Document).where(Document.source_item_id == "file-1")).scalar_one()
    assert stored.title == "mandate.docx"
    assert stored.file_type == "docx"


def test_sync_site_skips_unsupported_file_type(db_session):
    delta_client = _FakeDeltaClient(
        site_items=[DeltaItem(item_id="file-2", deleted=False, raw={"name": "notes.txt"})],
    )

    sync_site(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "site-1")

    docs = db_session.execute(select(Document)).scalars().all()
    assert docs == []


def test_run_full_sync_processes_all_mailboxes_and_sites(db_session):
    delta_client = _FakeDeltaClient(
        mail_users=["alice@company.com"],
        sites=["site-1"],
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Subject", "Body")},
        site_items=[],
    )

    run_full_sync(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com")

    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-1")).scalar_one()
    assert doc is not None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/indexing/test_sync.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.indexing.sync'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/indexing/sync.py`:
```python
from __future__ import annotations

import hashlib
import logging
import tempfile
from pathlib import Path

from sqlalchemy.orm import Session

from nextlvl.graph_client import GraphClient
from nextlvl.indexing.chunker import chunk_text
from nextlvl.indexing.embedder import OllamaEmbedder
from nextlvl.indexing.graph_delta_client import DeltaItem, GraphDeltaClient
from nextlvl.indexing.loader import (
    get_existing_content_hash,
    get_sync_state,
    soft_delete_document,
    update_sync_state,
    upsert_document,
)
from nextlvl.indexing.parsers import parse_docx, parse_email_body, parse_pdf, parse_xlsx

logger = logging.getLogger(__name__)

PARSERS_BY_EXTENSION = {
    ".pdf": parse_pdf,
    ".docx": parse_docx,
    ".xlsx": parse_xlsx,
}


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def sync_mailbox(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
    mailbox: str,
) -> None:
    state = get_sync_state(session, "email", mailbox)
    delta_token = state.delta_token if state else None

    try:
        items, new_delta_token = delta_client.sync_mailbox_messages(mailbox, delta_token)
    except Exception as exc:
        logger.exception("Failed to fetch mailbox delta for %s", mailbox)
        alert_client.send_mail(
            to=ops_alert_email,
            subject=f"Indexing: failed to sync mailbox {mailbox}",
            body=f"Could not fetch changes for mailbox {mailbox}:\n{exc}",
        )
        return

    for item in items:
        _process_mailbox_item(
            session, delta_client, embedder, alert_client, ops_alert_email, mailbox, item
        )

    update_sync_state(
        session,
        source_type="email",
        source_owner=mailbox,
        delta_token=new_delta_token,
        status="success",
    )


def _process_mailbox_item(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
    mailbox: str,
    item: DeltaItem,
) -> None:
    try:
        if item.deleted:
            soft_delete_document(session, "email", item.item_id)
            return

        subject, body = delta_client.download_message(mailbox, item.item_id)
        extracted = parse_email_body(subject=subject, body=body)
        content_hash = _content_hash(extracted.text)

        if get_existing_content_hash(session, "email", item.item_id) == content_hash:
            return

        chunks = chunk_text(extracted.text)
        embeddings = embedder.embed_batch([c.content for c in chunks]) if chunks else []

        upsert_document(
            session,
            source_type="email",
            source_item_id=item.item_id,
            source_owner=mailbox,
            title=subject,
            author=mailbox,
            file_type="email",
            content_hash=content_hash,
            chunks=chunks,
            embeddings=embeddings,
        )
    except Exception as exc:
        logger.exception("Failed to index mailbox item %s in %s", item.item_id, mailbox)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Indexing: failed to index email {item.item_id}",
                body=f"Mailbox {mailbox}, message {item.item_id}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for mailbox item %s", item.item_id)


def sync_site(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
    site_id: str,
) -> None:
    state = get_sync_state(session, "sharepoint_file", site_id)
    delta_token = state.delta_token if state else None

    try:
        items, new_delta_token = delta_client.sync_site_drive_items(site_id, delta_token)
    except Exception as exc:
        logger.exception("Failed to fetch SharePoint delta for site %s", site_id)
        alert_client.send_mail(
            to=ops_alert_email,
            subject=f"Indexing: failed to sync SharePoint site {site_id}",
            body=f"Could not fetch changes for site {site_id}:\n{exc}",
        )
        return

    for item in items:
        _process_site_item(
            session, delta_client, embedder, alert_client, ops_alert_email, site_id, item
        )

    update_sync_state(
        session,
        source_type="sharepoint_file",
        source_owner=site_id,
        delta_token=new_delta_token,
        status="success",
    )


def _process_site_item(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
    site_id: str,
    item: DeltaItem,
) -> None:
    try:
        if item.deleted:
            soft_delete_document(session, "sharepoint_file", item.item_id)
            return

        name = item.raw.get("name", "")
        extension = Path(name).suffix.lower()
        parser = PARSERS_BY_EXTENSION.get(extension)
        if parser is None:
            logger.info("Skipping unsupported file type: %s", name)
            return

        content = delta_client.download_drive_item_content(site_id, item.item_id)
        with tempfile.NamedTemporaryFile(suffix=extension, delete=False) as tmp:
            tmp.write(content)
            tmp_path = Path(tmp.name)

        try:
            extracted = parser(tmp_path)
        finally:
            tmp_path.unlink(missing_ok=True)

        content_hash = _content_hash(extracted.text)
        if get_existing_content_hash(session, "sharepoint_file", item.item_id) == content_hash:
            return

        chunks = chunk_text(extracted.text)
        embeddings = embedder.embed_batch([c.content for c in chunks]) if chunks else []

        upsert_document(
            session,
            source_type="sharepoint_file",
            source_item_id=item.item_id,
            source_owner=site_id,
            title=name,
            author=item.raw.get("createdBy", {}).get("user", {}).get("displayName"),
            file_type=extracted.file_type,
            content_hash=content_hash,
            chunks=chunks,
            embeddings=embeddings,
        )
    except Exception as exc:
        logger.exception("Failed to index SharePoint item %s in site %s", item.item_id, site_id)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Indexing: failed to index file {item.item_id}",
                body=f"Site {site_id}, item {item.item_id}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for site item %s", item.item_id)


def run_full_sync(
    session: Session,
    delta_client: GraphDeltaClient,
    embedder: OllamaEmbedder,
    alert_client: GraphClient,
    ops_alert_email: str,
) -> None:
    for mailbox in delta_client.list_mail_users():
        sync_mailbox(session, delta_client, embedder, alert_client, ops_alert_email, mailbox)

    for site_id in delta_client.list_sharepoint_sites():
        sync_site(session, delta_client, embedder, alert_client, ops_alert_email, site_id)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/indexing/test_sync.py -v`
Expected: PASS (8 passed)

- [ ] **Step 5: Run the full suite to confirm no regression**

Run: `pytest -v`
Expected: all tests pass

- [ ] **Step 6: Commit**

```bash
git add src/nextlvl/indexing/sync.py tests/indexing/test_sync.py
git commit -m "feat: add sync orchestrator with per-item failure isolation and ops alerting"
```

---

### Task 8: CLI entrypoint, config, and deployment docs

**Files:**
- Modify: `src/nextlvl/config.py` (add `ollama_base_url`, `ollama_embedding_model`, `alert_sender_mailbox` fields)
- Modify: `tests/test_config.py` (extend for the 3 new fields)
- Modify: `pyproject.toml` (add `nextlvl-index` console script)
- Create: `src/nextlvl/indexing_cli.py`
- Test: `tests/indexing/test_indexing_cli.py`
- Modify: `.env.example` (add the 3 new variables)
- Modify: `README.md` (document the indexing CLI, Ollama setup, Tesseract prerequisite)

**Interfaces:**
- Consumes: `make_session_factory` (Task 1/Phase 1); `GraphClient` (Phase 1); `OllamaEmbedder` (Task 4); `GraphDeltaClient` (Task 5); `run_full_sync` (Task 7).
- Produces: `main() -> None`, console script `nextlvl-index`; extended `Settings` with `ollama_base_url: str`, `ollama_embedding_model: str`, `alert_sender_mailbox: str`.

- [ ] **Step 1: Write the failing test for the extended config**

Replace `tests/test_config.py` in full with:
```python
import pytest

from nextlvl.config import Settings


REQUIRED_VARS = {
    "DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db",
    "GRAPH_TENANT_ID": "tenant-123",
    "GRAPH_CLIENT_ID": "client-123",
    "GRAPH_CLIENT_SECRET": "secret-123",
    "CUSTODIAN_MAILBOX": "custodian@company.com",
    "OPS_ALERT_EMAIL": "ops@company.com",
    "OLLAMA_EMBEDDING_MODEL": "mxbai-embed-large",
    "ALERT_SENDER_MAILBOX": "alerts@company.com",
}


def test_from_env_builds_settings(monkeypatch):
    for key, value in REQUIRED_VARS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)

    settings = Settings.from_env()

    assert settings.database_url == REQUIRED_VARS["DATABASE_URL"]
    assert settings.graph_tenant_id == REQUIRED_VARS["GRAPH_TENANT_ID"]
    assert settings.custodian_mailbox == REQUIRED_VARS["CUSTODIAN_MAILBOX"]
    assert settings.ops_alert_email == REQUIRED_VARS["OPS_ALERT_EMAIL"]
    assert settings.ollama_embedding_model == REQUIRED_VARS["OLLAMA_EMBEDDING_MODEL"]
    assert settings.alert_sender_mailbox == REQUIRED_VARS["ALERT_SENDER_MAILBOX"]
    assert settings.ollama_base_url == "http://localhost:11434"


def test_from_env_uses_explicit_ollama_base_url_when_set(monkeypatch):
    for key, value in REQUIRED_VARS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://gpu-server:11434")

    settings = Settings.from_env()

    assert settings.ollama_base_url == "http://gpu-server:11434"


def test_from_env_raises_on_missing_var(monkeypatch):
    for key, value in REQUIRED_VARS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GRAPH_CLIENT_SECRET")

    with pytest.raises(RuntimeError, match="GRAPH_CLIENT_SECRET"):
        Settings.from_env()
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_config.py -v`
Expected: FAIL — `Settings.from_env()` raises `RuntimeError: Missing required environment variable: OLLAMA_EMBEDDING_MODEL` (or similar), since the new fields don't exist yet.

- [ ] **Step 3: Extend `Settings`**

Replace `src/nextlvl/config.py` in full with:
```python
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    database_url: str
    graph_tenant_id: str
    graph_client_id: str
    graph_client_secret: str
    custodian_mailbox: str
    ops_alert_email: str
    ollama_embedding_model: str
    alert_sender_mailbox: str
    ollama_base_url: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=_require_env("DATABASE_URL"),
            graph_tenant_id=_require_env("GRAPH_TENANT_ID"),
            graph_client_id=_require_env("GRAPH_CLIENT_ID"),
            graph_client_secret=_require_env("GRAPH_CLIENT_SECRET"),
            custodian_mailbox=_require_env("CUSTODIAN_MAILBOX"),
            ops_alert_email=_require_env("OPS_ALERT_EMAIL"),
            ollama_embedding_model=_require_env("OLLAMA_EMBEDDING_MODEL"),
            alert_sender_mailbox=_require_env("ALERT_SENDER_MAILBOX"),
            ollama_base_url=os.environ.get("OLLAMA_BASE_URL", "http://localhost:11434"),
        )


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_config.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Write the failing CLI test**

`tests/indexing/test_indexing_cli.py`:
```python
import pytest

from nextlvl import indexing_cli
from nextlvl.config import Settings


@pytest.fixture()
def fake_settings():
    return Settings(
        database_url="postgresql://x",
        graph_tenant_id="t",
        graph_client_id="c",
        graph_client_secret="s",
        custodian_mailbox="custodian@company.com",
        ops_alert_email="ops@company.com",
        ollama_embedding_model="mxbai-embed-large",
        alert_sender_mailbox="alerts@company.com",
        ollama_base_url="http://localhost:11434",
    )


class FakeSessionContext:
    def __enter__(self):
        return object()

    def __exit__(self, *exc):
        return False


def test_main_wires_settings_into_run_full_sync(monkeypatch, fake_settings):
    captured = {}

    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: fake_settings))
    monkeypatch.setattr(
        indexing_cli, "make_session_factory", lambda url: (lambda: FakeSessionContext())
    )
    monkeypatch.setattr(indexing_cli, "GraphDeltaClient", lambda **kwargs: object())
    monkeypatch.setattr(indexing_cli, "OllamaEmbedder", lambda **kwargs: object())
    monkeypatch.setattr(indexing_cli, "GraphClient", lambda **kwargs: object())

    def fake_run_full_sync(session, delta_client, embedder, alert_client, ops_alert_email):
        captured["ops_alert_email"] = ops_alert_email

    monkeypatch.setattr(indexing_cli, "run_full_sync", fake_run_full_sync)

    indexing_cli.main()

    assert captured["ops_alert_email"] == "ops@company.com"
```

- [ ] **Step 6: Run test to verify it fails**

Run: `pytest tests/indexing/test_indexing_cli.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.indexing_cli'`

- [ ] **Step 7: Write the CLI implementation**

`src/nextlvl/indexing_cli.py`:
```python
from __future__ import annotations

import logging

from nextlvl.config import Settings
from nextlvl.db.session import make_session_factory
from nextlvl.graph_client import GraphClient
from nextlvl.indexing.embedder import OllamaEmbedder
from nextlvl.indexing.graph_delta_client import GraphDeltaClient
from nextlvl.indexing.sync import run_full_sync

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main() -> None:
    settings = Settings.from_env()
    session_factory = make_session_factory(settings.database_url)

    delta_client = GraphDeltaClient(
        tenant_id=settings.graph_tenant_id,
        client_id=settings.graph_client_id,
        client_secret=settings.graph_client_secret,
    )
    embedder = OllamaEmbedder(
        model=settings.ollama_embedding_model, base_url=settings.ollama_base_url
    )
    alert_client = GraphClient(
        tenant_id=settings.graph_tenant_id,
        client_id=settings.graph_client_id,
        client_secret=settings.graph_client_secret,
        mailbox=settings.alert_sender_mailbox,
    )

    with session_factory() as session:
        run_full_sync(session, delta_client, embedder, alert_client, settings.ops_alert_email)
        logger.info("Content indexing sync completed")


if __name__ == "__main__":
    main()
```

- [ ] **Step 8: Run test to verify it passes**

Run: `pytest tests/indexing/test_indexing_cli.py -v`
Expected: PASS (1 passed)

- [ ] **Step 9: Add the console script and new env vars**

Add to `pyproject.toml` under the existing `[project.scripts]` section:
```toml
nextlvl-index = "nextlvl.indexing_cli:main"
```

Add to `.env.example`:
```
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_EMBEDDING_MODEL=mxbai-embed-large
ALERT_SENDER_MAILBOX=alerts@yourcompany.com
```

- [ ] **Step 10: Update README.md**

Add a new section to `README.md`, after the existing "Running the ingestion pipeline" section:
```markdown
## Running the content indexing pipeline

### Prerequisites

- Ollama installed and running, with the embedding model pulled:
  ```bash
  ollama pull mxbai-embed-large
  ```
- Tesseract OCR installed (for scanned PDF pages):
  - Windows: `choco install tesseract`
  - Linux: `apt install tesseract-ocr`
- The `vector` PostgreSQL extension available (the `pgvector/pgvector:pg16`
  Docker image, or an equivalent managed Postgres with pgvector support).

### Running

```bash
alembic upgrade head       # applies the documents/document_chunks/sync_state schema
nextlvl-index               # syncs all mailboxes and SharePoint sites since last run
```

### Scheduled deployment

Same pattern as the custodian ingestion pipeline (see above) — add a cron
entry or Azure Function timer trigger calling `nextlvl-index` on a schedule
(e.g. hourly, since this pipeline uses incremental delta sync and is safe
to run more frequently than the once-daily custodian job).
```

- [ ] **Step 11: Run the full suite to confirm no regression**

Run: `pytest -v`
Expected: all tests pass (Phase 1's 35, plus this phase's new tests)

- [ ] **Step 12: Commit**

```bash
git add src/nextlvl/config.py tests/test_config.py src/nextlvl/indexing_cli.py tests/indexing/test_indexing_cli.py pyproject.toml .env.example README.md
git commit -m "feat: add content indexing CLI entrypoint, config, and deployment docs"
```

---

## Post-plan note

This completes Phase 2. The searchable index (`documents`/`document_chunks`
with hybrid vector + full-text search) is now ready for Phase 3 (email
intake + AI agent) to query against. Query-time access control (restricting
which mailbox/site content a given user can retrieve) is explicitly out of
scope here and belongs in Phase 3's retrieval design.
