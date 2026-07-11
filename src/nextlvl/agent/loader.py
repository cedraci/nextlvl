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
