from nextlvl.agent.loader import record_enquiry_and_draft
from nextlvl.agent.outcome_checker import check_pending_outcomes
from nextlvl.db.models import EnquiryDraft


class _FakeDeltaClient:
    def __init__(self, *, messages=None, sent_messages=None):
        self._messages = messages or {}
        self._sent_messages = sent_messages or {}

    def get_message(self, mailbox, message_id):
        return self._messages.get(message_id)

    def find_sent_message_in_conversation(self, mailbox, conversation_id, sent_after):
        return self._sent_messages.get(conversation_id)


def _seed_enquiry_and_draft(db_session, *, draft_text, draft_message_id, source_message_id="msg-1"):
    return record_enquiry_and_draft(
        db_session, mailbox="alice@company.com", source_message_id=source_message_id, client_id=None,
        status="drafted", retrieved_holdings=[], retrieved_chunk_ids=[],
        draft_text=draft_text, model_used="llama3.3:70b", draft_message_id=draft_message_id,
    )


def test_check_pending_outcomes_leaves_still_draft_messages_pending(db_session):
    _enquiry_id, draft_id = _seed_enquiry_and_draft(db_session, draft_text="Dear client...", draft_message_id="draft-1")
    delta_client = _FakeDeltaClient(messages={"draft-1": {"isDraft": True, "body": {"content": "Dear client..."}}})

    check_pending_outcomes(db_session, delta_client)

    stored = db_session.get(EnquiryDraft, draft_id)
    assert stored.outcome == "pending"


def test_check_pending_outcomes_marks_sent_when_body_unchanged(db_session):
    _enquiry_id, draft_id = _seed_enquiry_and_draft(db_session, draft_text="Dear client...", draft_message_id="draft-1")
    delta_client = _FakeDeltaClient(
        messages={"draft-1": {"isDraft": False, "body": {"content": "Dear client..."}}}
    )

    check_pending_outcomes(db_session, delta_client)

    stored = db_session.get(EnquiryDraft, draft_id)
    assert stored.outcome == "sent"
    assert stored.outcome_checked_at is not None


def test_check_pending_outcomes_marks_sent_when_only_whitespace_differs(db_session):
    # A purely cosmetic re-encoding difference (CRLF line endings, extra
    # internal spaces) must not be misclassified as an edit -- the outcome
    # checker should normalize whitespace before comparing.
    _enquiry_id, draft_id = _seed_enquiry_and_draft(
        db_session, draft_text="Dear client,\nThank you for reaching out.", draft_message_id="draft-1"
    )
    delta_client = _FakeDeltaClient(
        messages={
            "draft-1": {
                "isDraft": False,
                "body": {"content": "Dear client,\r\n  Thank you   for reaching out.  "},
            }
        }
    )

    check_pending_outcomes(db_session, delta_client)

    stored = db_session.get(EnquiryDraft, draft_id)
    assert stored.outcome == "sent"


def test_check_pending_outcomes_marks_edited_and_sent_when_body_differs(db_session):
    _enquiry_id, draft_id = _seed_enquiry_and_draft(db_session, draft_text="Dear client...", draft_message_id="draft-1")
    delta_client = _FakeDeltaClient(
        messages={"draft-1": {"isDraft": False, "body": {"content": "Dear client, edited version..."}}}
    )

    check_pending_outcomes(db_session, delta_client)

    stored = db_session.get(EnquiryDraft, draft_id)
    assert stored.outcome == "edited_and_sent"


def test_check_pending_outcomes_finds_sent_item_when_draft_message_gone(db_session):
    _enquiry_id, draft_id = _seed_enquiry_and_draft(db_session, draft_text="Dear client...", draft_message_id="draft-1")
    delta_client = _FakeDeltaClient(
        messages={
            "msg-1": {"conversationId": "conv-1"},  # the original enquiry message, still present
        },
        sent_messages={"conv-1": {"body": {"content": "Dear client..."}}},
    )

    check_pending_outcomes(db_session, delta_client)

    stored = db_session.get(EnquiryDraft, draft_id)
    assert stored.outcome == "sent"


def test_check_pending_outcomes_marks_discarded_when_nothing_found(db_session):
    _enquiry_id, draft_id = _seed_enquiry_and_draft(db_session, draft_text="Dear client...", draft_message_id="draft-1")
    delta_client = _FakeDeltaClient(messages={"msg-1": {"conversationId": "conv-1"}}, sent_messages={})

    check_pending_outcomes(db_session, delta_client)

    stored = db_session.get(EnquiryDraft, draft_id)
    assert stored.outcome == "discarded"


def test_check_pending_outcomes_isolates_failures_between_drafts(db_session):
    _e1, draft_id_1 = _seed_enquiry_and_draft(db_session, draft_text="Dear client A...", draft_message_id="draft-1")
    _e2, draft_id_2 = _seed_enquiry_and_draft(
        db_session, draft_text="Dear client B...", draft_message_id="draft-2", source_message_id="msg-2"
    )

    class _BrokenForFirstDraft(_FakeDeltaClient):
        def get_message(self, mailbox, message_id):
            if message_id == "draft-1":
                raise RuntimeError("Graph API exploded")
            return super().get_message(mailbox, message_id)

    delta_client = _BrokenForFirstDraft(
        messages={"draft-2": {"isDraft": False, "body": {"content": "Dear client B..."}}}
    )

    check_pending_outcomes(db_session, delta_client)

    stored_1 = db_session.get(EnquiryDraft, draft_id_1)
    stored_2 = db_session.get(EnquiryDraft, draft_id_2)
    assert stored_1.outcome == "pending"  # untouched due to the error, not corrupted
    assert stored_2.outcome == "sent"  # unaffected by the other draft's failure
