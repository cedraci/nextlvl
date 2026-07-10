from datetime import datetime, timezone

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from testcontainers.postgres import PostgresContainer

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


def test_alembic_migration_creates_expected_tables():
    # Uses its own dedicated, function-scoped container instead of the shared
    # `postgres_container`/`engine` fixtures, for the same reason as Phase 1's
    # equivalent test in tests/test_schema.py: alembic's raw CREATE TABLE
    # statements (no checkfirst) collide with Base.metadata.create_all()
    # (used by the `engine` fixture) if both ran against the same database.
    with PostgresContainer("pgvector/pgvector:pg16", driver="psycopg") as postgres_container:
        url = postgres_container.get_connection_url()
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")

        eng = create_engine(url)
        inspector = inspect(eng)
        assert {"documents", "document_chunks", "sync_state"} <= set(inspector.get_table_names())

        # Regression guard: Base.metadata.create_all() (used by every other test
        # in this suite, via the `engine` fixture) does NOT create these indexes,
        # since the ORM model classes declare no Index() objects -- only this
        # raw Alembic migration SQL does. The HNSW index on `embedding` and the
        # GIN index on `content_tsv` are the entire technical justification for
        # this project's single hybrid SQL query retrieval design, so their
        # existence must be asserted explicitly here.
        chunk_index_names = {idx["name"] for idx in inspector.get_indexes("document_chunks")}
        assert "ix_document_chunks_embedding" in chunk_index_names
        assert "ix_document_chunks_content_tsv" in chunk_index_names
