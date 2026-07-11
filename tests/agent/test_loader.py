from datetime import datetime, timezone

from nextlvl.agent.loader import (
    get_existing_enquiry,
    get_pending_drafts,
    record_enquiry_and_draft,
    update_draft_outcome,
)
from nextlvl.db.models import Enquiry, EnquiryDraft


def test_get_existing_enquiry_returns_none_when_absent(db_session):
    assert get_existing_enquiry(db_session, "alice@company.com", "msg-1") is None


def test_record_enquiry_and_draft_creates_both_rows_atomically(db_session):
    enquiry_id, draft_id = record_enquiry_and_draft(
        db_session,
        mailbox="alice@company.com",
        source_message_id="msg-1",
        client_id=None,
        status="drafted",
        retrieved_holdings=[{"instrument_name": "Acme Corp"}],
        retrieved_chunk_ids=[1, 2],
        draft_text="Dear client, ...",
        model_used="llama3.3:70b",
        draft_message_id="draft-msg-1",
    )

    enquiry = db_session.get(Enquiry, enquiry_id)
    assert enquiry.status == "drafted"
    assert enquiry.processed_at is not None

    draft = db_session.get(EnquiryDraft, draft_id)
    assert draft.enquiry_id == enquiry_id
    assert draft.retrieved_holdings == [{"instrument_name": "Acme Corp"}]
    assert draft.outcome == "pending"


def test_get_existing_enquiry_finds_it_after_record_enquiry_and_draft(db_session):
    enquiry_id, _draft_id = record_enquiry_and_draft(
        db_session, mailbox="alice@company.com", source_message_id="msg-1", client_id=None, status="drafted",
        retrieved_holdings=[], retrieved_chunk_ids=[], draft_text="text", model_used="llama3.3:70b",
        draft_message_id="draft-1",
    )

    found = get_existing_enquiry(db_session, "alice@company.com", "msg-1")

    assert found is not None
    assert found.id == enquiry_id


def test_get_pending_drafts_returns_only_pending_ones(db_session):
    _e1, pending_id = record_enquiry_and_draft(
        db_session, mailbox="alice@company.com", source_message_id="msg-1", client_id=None, status="drafted",
        retrieved_holdings=[], retrieved_chunk_ids=[], draft_text="pending draft", model_used="llama3.3:70b",
        draft_message_id="draft-1",
    )
    _e2, resolved_id = record_enquiry_and_draft(
        db_session, mailbox="alice@company.com", source_message_id="msg-2", client_id=None, status="drafted",
        retrieved_holdings=[], retrieved_chunk_ids=[], draft_text="resolved draft", model_used="llama3.3:70b",
        draft_message_id="draft-2",
    )
    update_draft_outcome(db_session, resolved_id, outcome="sent")

    pending = get_pending_drafts(db_session)

    assert [d.id for d in pending] == [pending_id]


def test_update_draft_outcome_sets_outcome_and_checked_at(db_session):
    _enquiry_id, draft_id = record_enquiry_and_draft(
        db_session, mailbox="alice@company.com", source_message_id="msg-1", client_id=None, status="drafted",
        retrieved_holdings=[], retrieved_chunk_ids=[], draft_text="draft text", model_used="llama3.3:70b",
        draft_message_id="draft-1",
    )

    update_draft_outcome(db_session, draft_id, outcome="edited_and_sent")

    stored = db_session.get(EnquiryDraft, draft_id)
    assert stored.outcome == "edited_and_sent"
    assert stored.outcome_checked_at is not None
