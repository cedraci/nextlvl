from sqlalchemy import select

from nextlvl.agent.enquiry_orchestrator import run_full_enquiry_sync, sync_enquiries_for_mailbox
from nextlvl.db.models import Client, Enquiry, EnquiryDraft
from nextlvl.indexing.graph_delta_client import DeltaItem
from nextlvl.indexing.loader import get_sync_state


class _FakeDeltaClient:
    def __init__(self, **kwargs):
        self.mailbox_items = kwargs.get("mailbox_items", [])
        self.mailbox_new_token = kwargs.get("mailbox_new_token", "tok-1")
        self.messages = kwargs.get("messages", {})
        self.mail_users = kwargs.get("mail_users", [])
        self.created_drafts = []

    def list_mail_users(self):
        return self.mail_users

    def sync_mailbox_messages(self, mailbox, delta_token):
        return self.mailbox_items, self.mailbox_new_token

    def download_message(self, mailbox, message_id):
        return self.messages[message_id]

    def create_draft_reply(self, mailbox, message_id, body_text):
        draft_id = f"draft-{message_id}"
        self.created_drafts.append((mailbox, message_id, body_text, draft_id))
        return draft_id


class _BrokenDeltaClient(_FakeDeltaClient):
    def download_message(self, mailbox, message_id):
        raise RuntimeError("Graph API exploded")


class _DeltaFetchFailsClient(_FakeDeltaClient):
    def sync_mailbox_messages(self, mailbox, delta_token):
        raise RuntimeError("Graph API delta endpoint down")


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


def test_sync_enquiries_drafts_reply_for_matched_client(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com"))
    db_session.commit()

    delta_client = _FakeDeltaClient(
        mailbox_items=[_flagged_item("msg-1", "jane@client.com")],
        messages={"msg-1": ("Portfolio question", "What is my balance?")},
    )

    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), _FakeAlertClient(),
        "ops@company.com", "alice@company.com",
    )

    enquiry = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-1")).scalar_one()
    assert enquiry.status == "drafted"
    assert enquiry.client_id is not None

    draft = db_session.execute(select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry.id)).scalar_one()
    assert draft.draft_message_id == "draft-msg-1"
    assert "thank you" in draft.draft_text.lower()
    assert len(delta_client.created_drafts) == 1


def test_sync_enquiries_flags_unmatched_client_but_still_drafts(db_session):
    delta_client = _FakeDeltaClient(
        mailbox_items=[_flagged_item("msg-1", "unknown@nowhere.com")],
        messages={"msg-1": ("Portfolio question", "What is my balance?")},
    )

    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), _FakeAlertClient(),
        "ops@company.com", "alice@company.com",
    )

    enquiry = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-1")).scalar_one()
    assert enquiry.status == "no_client_match"
    assert enquiry.client_id is None

    draft = db_session.execute(select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry.id)).scalar_one()
    assert "confirm" in draft.draft_text.lower()


def test_sync_enquiries_ignores_messages_without_trigger_category(db_session):
    delta_client = _FakeDeltaClient(
        mailbox_items=[
            DeltaItem(item_id="msg-1", deleted=False, raw={"categories": [], "from": {"emailAddress": {"address": "jane@client.com"}}})
        ],
        messages={"msg-1": ("Subject", "Body")},
    )

    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), _FakeAlertClient(),
        "ops@company.com", "alice@company.com",
    )

    assert db_session.execute(select(Enquiry)).scalars().all() == []


def test_sync_enquiries_skips_already_processed_message(db_session):
    delta_client = _FakeDeltaClient(
        mailbox_items=[_flagged_item("msg-1", "jane@client.com")],
        messages={"msg-1": ("Subject", "Body")},
    )

    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), _FakeAlertClient(),
        "ops@company.com", "alice@company.com",
    )
    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), _FakeAlertClient(),
        "ops@company.com", "alice@company.com",
    )

    assert len(delta_client.created_drafts) == 1


def test_sync_enquiries_alerts_and_continues_on_item_failure(db_session):
    delta_client = _BrokenDeltaClient(mailbox_items=[_flagged_item("msg-1", "jane@client.com")])
    alert_client = _FakeAlertClient()

    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), alert_client,
        "ops@company.com", "alice@company.com",
    )

    assert len(alert_client.sent) == 1
    assert "msg-1" in alert_client.sent[0]["subject"]

    # The item's genuine failure must leave a durable audit trace instead of
    # vanishing with zero DB trace: a real Enquiry row with status="failed"
    # for this source_message_id, even though no EnquiryDraft was ever
    # created.
    enquiry = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-1")).scalar_one()
    assert enquiry.status == "failed"
    assert enquiry.mailbox == "alice@company.com"
    assert db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry.id)
    ).scalar_one_or_none() is None


def test_sync_enquiries_records_failed_enquiry_with_matched_client_id(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com"))
    db_session.commit()

    delta_client = _BrokenDeltaClient(mailbox_items=[_flagged_item("msg-1", "jane@client.com")])
    alert_client = _FakeAlertClient()

    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), alert_client,
        "ops@company.com", "alice@company.com",
    )

    # _BrokenDeltaClient fails in download_message, which runs AFTER client
    # matching -- so the failed row should still carry the matched client_id
    # rather than losing that context.
    enquiry = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-1")).scalar_one()
    assert enquiry.status == "failed"
    client = db_session.execute(select(Client).where(Client.email == "jane@client.com")).scalar_one()
    assert enquiry.client_id == client.client_id


def test_sync_enquiries_advances_delta_token_after_batch(db_session):
    delta_client = _FakeDeltaClient(
        mailbox_items=[_flagged_item("msg-1", "jane@client.com")],
        messages={"msg-1": ("Subject", "Body")},
        mailbox_new_token="new-token-123",
    )

    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), _FakeAlertClient(),
        "ops@company.com", "alice@company.com",
    )

    state = get_sync_state(db_session, "enquiry_flag", "alice@company.com")
    assert state.delta_token == "new-token-123"


def test_sync_enquiries_does_not_advance_delta_token_when_batch_fetch_fails(db_session):
    delta_client = _DeltaFetchFailsClient()
    alert_client = _FakeAlertClient()

    sync_enquiries_for_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), alert_client,
        "ops@company.com", "alice@company.com",
    )

    assert get_sync_state(db_session, "enquiry_flag", "alice@company.com") is None
    assert db_session.execute(select(Enquiry)).scalars().all() == []
    assert len(alert_client.sent) == 1
    assert "alice@company.com" in alert_client.sent[0]["subject"]


class _FlakyRecordSession:
    """Wraps a real session so a chosen commit() call raises -- simulating a
    failure during record_enquiry_and_draft's single commit for one item.
    Proves _process_enquiry_item's session.rollback() (in its except block)
    discards BOTH the pending Enquiry and pending EnquiryDraft inserts for
    that item as a unit, rather than leaving either to be silently flushed by
    a later item's commit in the same batch -- the exact class of bug the
    content-indexing phase's final review found and fixed reactively; here
    it's guarded against from the start, and record_enquiry_and_draft's
    single-commit design (Task 6) means there's no partial-write state
    between the two rows to begin with.
    """

    def __init__(self, real_session, fail_on_call: int):
        self._real = real_session
        self._fail_on_call = fail_on_call
        self._commit_calls = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def commit(self):
        self._commit_calls += 1
        if self._commit_calls == self._fail_on_call:
            raise RuntimeError("simulated commit failure")
        self._real.commit()


def test_sync_enquiries_rolls_back_both_rows_when_record_enquiry_and_draft_commit_fails(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com"))
    db_session.commit()

    # msg-1 processes and commits successfully first (commit call #1). msg-2's
    # record_enquiry_and_draft call makes the SECOND commit() call in this
    # batch -- fail exactly that one so msg-2's Enquiry/EnquiryDraft inserts
    # are flushed (pending) but never committed. This is the direction that
    # matters most: a rollback triggered by a LATER item's failure must never
    # be able to reach backwards and undo an EARLIER item's already-committed
    # work, since rollback() only reverts the current (new) transaction that
    # began after the prior commit -- never a transaction that already
    # committed. (The reverse direction -- an earlier item failing, a later
    # item still succeeding -- is covered by
    # test_run_full_enquiry_sync_isolates_failing_mailbox_from_remaining_mailboxes
    # and by ordinary per-item independence; this test isolates the specific
    # "does rollback ever eat a prior committed item" concern.)
    flaky = _FlakyRecordSession(db_session, fail_on_call=2)
    delta_client = _FakeDeltaClient(
        mailbox_items=[_flagged_item("msg-1", "jane@client.com"), _flagged_item("msg-2", "jane@client.com")],
        messages={"msg-1": ("Subject 1", "Body 1"), "msg-2": ("Subject 2", "Body 2")},
    )
    alert_client = _FakeAlertClient()

    sync_enquiries_for_mailbox(
        flaky, delta_client, _FakeEmbedder(), _FakeDrafter(), alert_client,
        "ops@company.com", "alice@company.com",
    )

    # msg-1's rows survive intact -- they were committed before msg-2 ever
    # failed, so the later rollback cannot have touched them.
    enquiry_1 = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-1")).scalar_one()
    draft_1 = db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry_1.id)
    ).scalar_one()
    assert draft_1.draft_message_id == "draft-msg-1"

    # Neither of msg-2's ORIGINAL rows survives -- both were pending in the
    # same transaction and both were discarded together by the rollback.
    # (The failure handler then records its OWN fresh audit row below, via a
    # separate flush/commit -- that is not a survivor of the rolled-back
    # transaction, it is new evidence written after the rollback completed.)
    assert db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.draft_message_id == "draft-msg-2")
    ).scalar_one_or_none() is None

    # The failure handler records a durable audit row for msg-2 after the
    # rollback, with status="failed" and no associated EnquiryDraft.
    enquiry_2 = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-2")).scalar_one()
    assert enquiry_2.status == "failed"
    assert db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry_2.id)
    ).scalar_one_or_none() is None

    assert len(alert_client.sent) == 1
    assert "msg-2" in alert_client.sent[0]["subject"]


def test_run_full_enquiry_sync_isolates_failing_mailbox_from_remaining_mailboxes(db_session):
    delta_client = _FakeDeltaClient(mail_users=["broken@company.com", "alice@company.com"])
    delta_client.mailbox_items = [_flagged_item("msg-1", "jane@client.com")]
    delta_client.messages = {"msg-1": ("Subject", "Body")}

    original_sync = delta_client.sync_mailbox_messages

    def sync_mailbox_messages(mailbox, delta_token):
        if mailbox == "broken@company.com":
            raise RuntimeError("unexpected DB error syncing this mailbox")
        return original_sync(mailbox, delta_token)

    delta_client.sync_mailbox_messages = sync_mailbox_messages
    alert_client = _FakeAlertClient()

    run_full_enquiry_sync(
        db_session, delta_client, _FakeEmbedder(), _FakeDrafter(), alert_client, "ops@company.com"
    )

    assert len(delta_client.created_drafts) == 1
    assert any("broken@company.com" in a["subject"] for a in alert_client.sent)
