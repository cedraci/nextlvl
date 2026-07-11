from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from nextlvl.db.models import Account, Document, DocumentChunk, HoldingsSnapshot

DEFAULT_TOP_K = 5


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: int
    document_id: int
    content: str


def fetch_latest_holdings(session: Session, client_id: int) -> list[HoldingsSnapshot]:
    latest_date_subq = (
        select(
            HoldingsSnapshot.account_id,
            func.max(HoldingsSnapshot.as_of_date).label("max_date"),
        )
        .group_by(HoldingsSnapshot.account_id)
        .subquery()
    )

    stmt = (
        select(HoldingsSnapshot)
        .join(Account, Account.account_id == HoldingsSnapshot.account_id)
        .join(
            latest_date_subq,
            (latest_date_subq.c.account_id == HoldingsSnapshot.account_id)
            & (latest_date_subq.c.max_date == HoldingsSnapshot.as_of_date),
        )
        .where(Account.client_id == client_id)
    )
    return list(session.execute(stmt).scalars().all())


def holdings_to_dicts(snapshots: list[HoldingsSnapshot]) -> list[dict]:
    return [
        {
            "account_id": s.account_id,
            "as_of_date": s.as_of_date.isoformat(),
            "instrument_id": s.instrument_id,
            "instrument_name": s.instrument_name,
            "quantity": float(s.quantity),
            "price": float(s.price),
            "market_value": float(s.market_value),
            "currency": s.currency,
        }
        for s in snapshots
    ]


def search_content(
    session: Session, embedder, query_text: str, *, top_k: int = DEFAULT_TOP_K
) -> list[RetrievedChunk]:
    [query_embedding] = embedder.embed_batch([query_text])

    vector_score = 1 - DocumentChunk.embedding.cosine_distance(query_embedding)
    text_score = func.ts_rank_cd(DocumentChunk.content_tsv, func.plainto_tsquery("english", query_text))
    combined_score = (vector_score + text_score).label("combined_score")

    stmt = (
        select(DocumentChunk.id, DocumentChunk.document_id, DocumentChunk.content)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(Document.deleted_at.is_(None))
        .order_by(combined_score.desc())
        .limit(top_k)
    )
    rows = session.execute(stmt).all()
    return [RetrievedChunk(chunk_id=r.id, document_id=r.document_id, content=r.content) for r in rows]
