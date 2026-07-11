import pytest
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


def test_upsert_document_with_no_extractable_content_stores_zero_chunks(db_session):
    doc_id = upsert_document(
        db_session,
        source_type="email",
        source_item_id="msg-empty",
        source_owner="alice@company.com",
        title="Empty",
        author="alice@company.com",
        file_type="email",
        content_hash="hash-empty",
        chunks=[],
        embeddings=[],
    )

    doc = db_session.get(Document, doc_id)
    assert doc is not None
    chunks = db_session.execute(
        select(DocumentChunk).where(DocumentChunk.document_id == doc_id)
    ).scalars().all()
    assert chunks == []


def test_upsert_document_raises_on_mismatched_chunks_and_embeddings_length(db_session):
    with pytest.raises(ValueError, match="same length"):
        upsert_document(
            db_session,
            source_type="email",
            source_item_id="msg-mismatch",
            source_owner="alice@company.com",
            title="Subject",
            author="alice@company.com",
            file_type="email",
            content_hash="hash1",
            chunks=[Chunk(index=0, content="a"), Chunk(index=1, content="b")],
            embeddings=[[0.1] * 1024],
        )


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


def test_get_existing_content_hash_returns_none_for_soft_deleted_document(db_session):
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

    assert get_existing_content_hash(db_session, "email", "msg-1") is None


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
