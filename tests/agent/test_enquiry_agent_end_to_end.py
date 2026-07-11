"""End-to-end coverage for the full enquiry-agent pipeline: flag -> match ->
retrieve -> draft -> Outlook draft -> audit row -> later reconciliation.

Unlike tests/agent/test_enquiry_orchestrator.py (which exercises the
orchestrator alone) and tests/agent/test_outcome_checker.py (which seeds
Enquiry/EnquiryDraft rows directly via record_enquiry_and_draft, bypassing
the orchestrator entirely), this test runs the REAL run_full_enquiry_sync
followed by the REAL check_pending_outcomes against a single fake Graph
delta client, so the cross-task data handoff (draft_message_id, created_at,
enquiry.source_message_id, mailbox -- produced by the orchestrator, consumed
by the outcome checker) is actually exercised at runtime rather than only
verified by manual inspection.
"""

from sqlalchemy import select

from nextlvl.agent.enquiry_orchestrator import run_full_enquiry_sync
from nextlvl.agent.outcome_checker import check_pending_outcomes
from nextlvl.db.models import Client, Enquiry, EnquiryDraft
from nextlvl.indexing.graph_delta_client import DeltaItem


class _FakeDeltaClient:
    """A single fake Graph delta client implementing both the methods the
    orchestrator needs (sync_mailbox_messages, download_message,
    create_draft_reply, list_mail_users) and the methods the outcome checker
    needs (get_message, find_sent_message_in_conversation), so the same
    instance can be driven through both phases of the pipeline.
    """

    def __init__(self):
        self.mail_users: list[str] = []
        self.mailbox_items: list[DeltaItem] = []
        self.mailbox_new_token = "tok-1"
        self.messages: dict[str, tuple[str, str]] = {}
        self.created_drafts: dict[str, dict] = {}
        self.get_message_responses: dict[str, dict | None] = {}
        self.sent_messages: dict[str, dict | None] = {}

    # -- orchestrator side --
    def list_mail_users(self):
        return self.mail_users

    def sync_mailbox_messages(self, mailbox, delta_token):
        return self.mailbox_items, self.mailbox_new_token

    def download_message(self, mailbox, message_id):
        return self.messages[message_id]

    def create_draft_reply(self, mailbox, message_id, body_text):
        draft_id = f"draft-{message_id}"
        self.created_drafts[message_id] = {
            "mailbox": mailbox,
            "draft_id": draft_id,
            "body_text": body_text,
        }
        return draft_id

    # -- outcome-checker side --
    def get_message(self, mailbox, message_id):
        return self.get_message_responses.get(message_id)

    def find_sent_message_in_conversation(self, mailbox, conversation_id, sent_after):
        return self.sent_messages.get(conversation_id)


class _FakeAlertClient:
    def __init__(self):
        self.sent = []

    def send_mail(self, *, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})


class _FakeEmbedder:
    def embed_batch(self, texts):
        return [[0.1] * 1024 for _ in texts]


class _FakeDrafter:
    model = "llama3.3:70b"

    def draft_reply(self, *, system_prompt, user_prompt):
        return "Dear client, thank you for reaching out."


def _flagged_item(item_id, sender_email):
    return DeltaItem(
        item_id=item_id,
        deleted=False,
        raw={"categories": ["Draft-Reply"], "from": {"emailAddress": {"address": sender_email}}},
    )


def test_full_pipeline_from_sync_through_outcome_check(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com"))
    db_session.commit()

    delta_client = _FakeDeltaClient()
    delta_client.mail_users = ["alice@company.com"]
    delta_client.mailbox_items = [
        _flagged_item("msg-1", "jane@client.com"),  # matched client
        _flagged_item("msg-2", "unknown@nowhere.com"),  # unmatched sender
    ]
    delta_client.messages = {
        "msg-1": ("Portfolio question", "What is my balance?"),
        "msg-2": ("Another question", "Can you help me with my account?"),
    }

    # --- Phase A: real orchestrator run ---
    run_full_enquiry_sync(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), _FakeAlertClient(), "ops@company.com",
    )

    assert len(delta_client.created_drafts) == 2

    enquiry_1 = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-1")).scalar_one()
    assert enquiry_1.status == "drafted"
    assert enquiry_1.client_id is not None
    assert enquiry_1.mailbox == "alice@company.com"

    enquiry_2 = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-2")).scalar_one()
    assert enquiry_2.status == "no_client_match"
    assert enquiry_2.client_id is None

    draft_1 = db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry_1.id)
    ).scalar_one()
    draft_2 = db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry_2.id)
    ).scalar_one()

    assert draft_1.draft_message_id == "draft-msg-1"
    assert draft_2.draft_message_id == "draft-msg-2"
    assert draft_1.outcome == "pending"
    assert draft_2.outcome == "pending"
    assert "thank you" in draft_1.draft_text.lower()
    assert "confirm" in draft_2.draft_text.lower()  # NO_CLIENT_MATCH_NOTE prefix

    # --- Phase B: real outcome checker run ---
    # msg-1's draft was sent verbatim (unedited) -- should resolve to "sent".
    # msg-2's draft is still sitting untouched in the mailbox's Drafts folder
    # -- should remain "pending".
    delta_client.get_message_responses = {
        "draft-msg-1": {"isDraft": False, "body": {"content": draft_1.draft_text}},
        "draft-msg-2": {"isDraft": True, "body": {"content": draft_2.draft_text}},
    }

    check_pending_outcomes(db_session, delta_client)

    stored_1 = db_session.get(EnquiryDraft, draft_1.id)
    stored_2 = db_session.get(EnquiryDraft, draft_2.id)

    assert stored_1.outcome == "sent"
    assert stored_1.outcome_checked_at is not None
    assert stored_2.outcome == "pending"
    assert stored_2.outcome_checked_at is None
