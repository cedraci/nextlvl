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
