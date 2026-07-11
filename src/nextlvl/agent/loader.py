from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from nextlvl.db.models import Enquiry, EnquiryDraft


def get_existing_enquiry(session: Session, mailbox: str, source_message_id: str) -> Enquiry | None:
    stmt = select(Enquiry).where(
        Enquiry.mailbox == mailbox, Enquiry.source_message_id == source_message_id
    )
    return session.execute(stmt).scalar_one_or_none()


def record_enquiry_and_draft(
    session: Session,
    *,
    mailbox: str,
    source_message_id: str,
    client_id: int | None,
    status: str,
    retrieved_holdings: list[dict],
    retrieved_chunk_ids: list[int],
    draft_text: str,
    model_used: str,
    draft_message_id: str,
) -> tuple[int, int]:
    enquiry = Enquiry(
        mailbox=mailbox,
        source_message_id=source_message_id,
        client_id=client_id,
        status=status,
        processed_at=datetime.now(timezone.utc),
    )
    session.add(enquiry)
    session.flush()

    draft = EnquiryDraft(
        enquiry_id=enquiry.id,
        retrieved_holdings=retrieved_holdings,
        retrieved_chunk_ids=retrieved_chunk_ids,
        draft_text=draft_text,
        model_used=model_used,
        draft_message_id=draft_message_id,
    )
    session.add(draft)
    session.flush()

    session.commit()
    return enquiry.id, draft.id


def record_failed_enquiry(
    session: Session,
    *,
    mailbox: str,
    source_message_id: str,
    client_id: int | None,
    error_message: str,
) -> int:
    """Record a durable audit trace for an enquiry item that failed with a
    genuine error (Graph API down, Ollama unreachable, DB error, etc.).

    No EnquiryDraft row is created here -- a draft may never have been
    generated, and EnquiryDraft.draft_text/draft_message_id are NOT NULL at
    the DB level, so there is nothing valid to write there in the general
    case. The Enquiry model has no dedicated column for free-text error
    detail (unlike IngestionRun.error_message); status="failed" is itself
    the audit signal here, and the actual error text remains available in
    the ops alert email and application logs. `error_message` is accepted
    for interface symmetry / future use and to make call sites
    self-documenting, but is intentionally not persisted anywhere today.
    """
    enquiry = Enquiry(
        mailbox=mailbox,
        source_message_id=source_message_id,
        client_id=client_id,
        status="failed",
        processed_at=datetime.now(timezone.utc),
    )
    session.add(enquiry)
    session.flush()
    session.commit()
    return enquiry.id


def get_pending_drafts(session: Session) -> list[EnquiryDraft]:
    stmt = select(EnquiryDraft).where(EnquiryDraft.outcome == "pending")
    return list(session.execute(stmt).scalars().all())


def update_draft_outcome(session: Session, draft_id: int, *, outcome: str) -> None:
    draft = session.get(EnquiryDraft, draft_id)
    if draft is None:
        raise ValueError(f"No EnquiryDraft found with id={draft_id}")
    draft.outcome = outcome
    draft.outcome_checked_at = datetime.now(timezone.utc)
    session.commit()
