from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from nextlvl.agent.loader import get_pending_drafts, update_draft_outcome
from nextlvl.db.models import Enquiry

logger = logging.getLogger(__name__)


def check_pending_outcomes(session: Session, delta_client) -> None:
    for draft in get_pending_drafts(session):
        try:
            _check_single_outcome(session, delta_client, draft)
        except Exception:
            session.rollback()
            logger.exception("Failed to check outcome for draft %s", draft.id)


def _check_single_outcome(session: Session, delta_client, draft) -> None:
    enquiry = session.get(Enquiry, draft.enquiry_id)
    message = delta_client.get_message(enquiry.mailbox, draft.draft_message_id)

    if message is not None and message.get("isDraft"):
        return

    if message is not None and not message.get("isDraft"):
        _resolve_outcome_from_message(session, draft, message)
        return

    original = delta_client.get_message(enquiry.mailbox, enquiry.source_message_id)
    conversation_id = original.get("conversationId") if original is not None else None

    sent_message = None
    if conversation_id is not None:
        sent_message = delta_client.find_sent_message_in_conversation(
            enquiry.mailbox, conversation_id, draft.created_at
        )

    if sent_message is not None:
        _resolve_outcome_from_message(session, draft, sent_message)
    else:
        update_draft_outcome(session, draft.id, outcome="discarded")


def _normalize_body(text: str) -> str:
    # Collapse all whitespace (including CRLF vs LF line-ending differences)
    # so a purely cosmetic re-encoding of the same text isn't misclassified
    # as an edit.
    return " ".join(text.split())


def _resolve_outcome_from_message(session: Session, draft, message: dict) -> None:
    sent_body = message.get("body", {}).get("content", "")
    outcome = (
        "sent" if _normalize_body(sent_body) == _normalize_body(draft.draft_text) else "edited_and_sent"
    )
    update_draft_outcome(session, draft.id, outcome=outcome)
