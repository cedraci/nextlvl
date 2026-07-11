from datetime import datetime, timezone

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from nextlvl.agent.loader import (
    get_existing_enquiry,
    get_pending_drafts,
    record_enquiry_and_draft,
    record_failed_enquiry,
    update_draft_outcome,
)
from nextlvl.db.models import Client, Enquiry, EnquiryDraft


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


def test_record_enquiry_and_draft_rolls_back_enquiry_when_draft_insert_fails(db_session):
    # draft_text is NOT NULL at the DB level. Passing None forces the second
    # flush() (the EnquiryDraft insert) to raise, AFTER the first flush()
    # already sent the Enquiry insert to the DB (uncommitted). This proves
    # the atomicity invariant record_enquiry_and_draft exists for: since
    # session.commit() is never reached, the caller's rollback (the same
    # responsibility the orchestrator's except block takes on for a real
    # failure) discards the Enquiry row too -- there is no split-commit
    # window where the Enquiry could survive without its EnquiryDraft.
    with pytest.raises(IntegrityError):
        record_enquiry_and_draft(
            db_session, mailbox="alice@company.com", source_message_id="msg-1", client_id=None,
            status="drafted", retrieved_holdings=[], retrieved_chunk_ids=[], draft_text=None,
            model_used="llama3.3:70b", draft_message_id="draft-1",
        )
    db_session.rollback()

    assert get_existing_enquiry(db_session, "alice@company.com", "msg-1") is None


def test_get_existing_enquiry_finds_it_after_record_enquiry_and_draft(db_session):
    enquiry_id, _draft_id = record_enquiry_and_draft(
        db_session, mailbox="alice@company.com", source_message_id="msg-1", client_id=None, status="drafted",
        retrieved_holdings=[], retrieved_chunk_ids=[], draft_text="text", model_used="llama3.3:70b",
        draft_message_id="draft-1",
    )

    found = get_existing_enquiry(db_session, "alice@company.com", "msg-1")

    assert found is not None
    assert found.id == enquiry_id


def test_record_failed_enquiry_creates_enquiry_row_with_failed_status(db_session):
    enquiry_id = record_failed_enquiry(
        db_session,
        mailbox="alice@company.com",
        source_message_id="msg-1",
        client_id=None,
        error_message="Ollama unreachable: connection refused",
    )

    enquiry = db_session.get(Enquiry, enquiry_id)
    assert enquiry is not None
    assert enquiry.status == "failed"
    assert enquiry.mailbox == "alice@company.com"
    assert enquiry.source_message_id == "msg-1"
    assert enquiry.client_id is None
    assert enquiry.processed_at is not None

    # No EnquiryDraft row should ever be created for a failed enquiry -- a
    # draft may never have been generated, and draft_text/draft_message_id
    # are NOT NULL at the DB level.
    assert db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry_id)
    ).scalar_one_or_none() is None


def test_record_failed_enquiry_stores_client_id_when_known(db_session):
    client = Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com")
    db_session.add(client)
    db_session.commit()

    enquiry_id = record_failed_enquiry(
        db_session,
        mailbox="alice@company.com",
        source_message_id="msg-2",
        client_id=client.client_id,
        error_message="DB error mid-processing",
    )

    enquiry = db_session.get(Enquiry, enquiry_id)
    assert enquiry.client_id == client.client_id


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


def test_update_draft_outcome_raises_clear_error_for_missing_draft(db_session):
    with pytest.raises(ValueError, match="No EnquiryDraft found"):
        update_draft_outcome(db_session, 999999, outcome="sent")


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
