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
        Document.source_type == source_type,
        Document.source_item_id == source_item_id,
        Document.deleted_at.is_(None),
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
    if len(chunks) != len(embeddings):
        raise ValueError(
            f"chunks and embeddings must be the same length, got {len(chunks)} chunks "
            f"and {len(embeddings)} embeddings"
        )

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
            session.rollback()  # a failed commit leaves the session dirty; must roll back before retrying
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
