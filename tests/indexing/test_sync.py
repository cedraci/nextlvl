import hashlib

from sqlalchemy import select

from nextlvl.db.models import Document
from nextlvl.indexing.chunker import Chunk
from nextlvl.indexing.graph_delta_client import DeltaItem
from nextlvl.indexing.loader import get_sync_state, soft_delete_document, upsert_document
from nextlvl.indexing.sync import run_full_sync, sync_mailbox, sync_site


class _FakeDeltaClient:
    def __init__(self, **kwargs):
        self.mailbox_items = kwargs.get("mailbox_items", [])
        self.mailbox_new_token = kwargs.get("mailbox_new_token", "tok-mail")
        self.site_items = kwargs.get("site_items", [])
        self.site_new_token = kwargs.get("site_new_token", "tok-site")
        self.messages = kwargs.get("messages", {})
        self.drive_files = kwargs.get("drive_files", {})
        self.mail_users = kwargs.get("mail_users", [])
        self.sites = kwargs.get("sites", [])

    def list_mail_users(self):
        return self.mail_users

    def list_sharepoint_sites(self):
        return self.sites

    def sync_mailbox_messages(self, mailbox, delta_token):
        return self.mailbox_items, self.mailbox_new_token

    def sync_site_drive_items(self, site_id, delta_token):
        return self.site_items, self.site_new_token

    def download_message(self, mailbox, message_id):
        return self.messages[message_id]

    def download_drive_item_content(self, site_id, item_id):
        return self.drive_files[item_id]


class _BrokenDeltaClient(_FakeDeltaClient):
    def download_message(self, mailbox, message_id):
        raise RuntimeError("Graph API exploded")


class _PartiallyBrokenDeltaClient(_FakeDeltaClient):
    """Fails only for one specific item_id; others succeed normally."""

    def __init__(self, *, failing_item_id, **kwargs):
        super().__init__(**kwargs)
        self._failing_item_id = failing_item_id

    def download_message(self, mailbox, message_id):
        if message_id == self._failing_item_id:
            raise RuntimeError("Graph API exploded")
        return self.messages[message_id]

    def download_drive_item_content(self, site_id, item_id):
        if item_id == self._failing_item_id:
            raise RuntimeError("Graph API exploded")
        return self.drive_files[item_id]


class _DeltaFetchFailsClient(_FakeDeltaClient):
    def sync_mailbox_messages(self, mailbox, delta_token):
        raise RuntimeError("Graph API delta endpoint down")

    def sync_site_drive_items(self, site_id, delta_token):
        raise RuntimeError("Graph API delta endpoint down")


class _SourceRaisesUnexpectedlyClient(_FakeDeltaClient):
    """Simulates an exception escaping a whole sync_mailbox/sync_site call
    for one specific mailbox/site (e.g. a DB error from get_sync_state /
    update_sync_state, which run outside any per-item try/except), while
    every other source in the batch behaves normally. Raising from
    sync_mailbox_messages itself is the simplest way to make an exception
    escape all the way out of sync_mailbox for that one mailbox, since that
    call is what run_full_sync -> sync_mailbox invokes right after
    get_sync_state.
    """

    def __init__(
        self,
        *,
        failing_mailbox=None,
        failing_site=None,
        mailbox_items_by_mailbox=None,
        site_items_by_site=None,
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._failing_mailbox = failing_mailbox
        self._failing_site = failing_site
        self._mailbox_items_by_mailbox = mailbox_items_by_mailbox or {}
        self._site_items_by_site = site_items_by_site or {}

    def sync_mailbox_messages(self, mailbox, delta_token):
        if mailbox == self._failing_mailbox:
            raise RuntimeError("unexpected DB error syncing this mailbox")
        return self._mailbox_items_by_mailbox.get(mailbox, []), self.mailbox_new_token

    def sync_site_drive_items(self, site_id, delta_token):
        if site_id == self._failing_site:
            raise RuntimeError("unexpected DB error syncing this site")
        return self._site_items_by_site.get(site_id, []), self.site_new_token

    def download_message(self, mailbox, message_id):
        return self.messages[message_id]


class _FakeAlertClient:
    def __init__(self):
        self.sent = []

    def send_mail(self, *, to, subject, body):
        self.sent.append({"to": to, "subject": subject, "body": body})


class _AlwaysFailingAlertClient:
    def send_mail(self, *, to, subject, body):
        raise RuntimeError("SMTP relay unreachable")


class _FakeEmbedder:
    def __init__(self):
        self.call_count = 0

    def embed_batch(self, texts):
        self.call_count += 1
        return [[0.1] * 1024 for _ in texts]


class _WrongDimensionEmbedder:
    """Returns embedding vectors of the wrong pgvector dimension for chunks
    whose content contains a marker string; all other chunks get correctly
    sized vectors. Used to simulate a failure that occurs AFTER the Document
    row's INSERT ... ON CONFLICT has been sent to the session inside
    _do_upsert_document (during the chunk insert), rather than before any DB
    write at all -- pgvector raises a client-side error on the wrong-sized
    vector, but only once the Document upsert statement has already been
    executed against the shared session.
    """

    def __init__(self, *, bad_marker: str):
        self._bad_marker = bad_marker
        self.call_count = 0

    def embed_batch(self, texts):
        self.call_count += 1
        if any(self._bad_marker in t for t in texts):
            return [[0.1, 0.2, 0.3] for _ in texts]
        return [[0.1] * 1024 for _ in texts]


def test_sync_mailbox_indexes_new_message(db_session):
    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Portfolio question", "What is my balance?")},
    )

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com"
    )

    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-1")).scalar_one()
    assert doc.title == "Portfolio question"


def test_sync_mailbox_soft_deletes_removed_message(db_session):
    upsert_document(
        db_session,
        source_type="email",
        source_item_id="msg-1",
        source_owner="alice@company.com",
        title="Old subject",
        author="alice@company.com",
        file_type="email",
        content_hash="hash1",
        chunks=[Chunk(index=0, content="body")],
        embeddings=[[0.1] * 1024],
    )
    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=True, raw={"@removed": {}})]
    )

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com"
    )

    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-1")).scalar_one()
    assert doc.deleted_at is not None


def test_sync_mailbox_skips_unchanged_content(db_session):
    text = "Subject: Portfolio question\n\nSame body"
    upsert_document(
        db_session,
        source_type="email",
        source_item_id="msg-1",
        source_owner="alice@company.com",
        title="Portfolio question",
        author="alice@company.com",
        file_type="email",
        content_hash=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        chunks=[Chunk(index=0, content="body")],
        embeddings=[[0.1] * 1024],
    )
    embedder = _FakeEmbedder()
    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Portfolio question", "Same body")},
    )

    sync_mailbox(db_session, delta_client, embedder, _FakeAlertClient(), "ops@company.com", "alice@company.com")

    assert embedder.call_count == 0


def test_sync_mailbox_alerts_and_continues_on_item_failure(db_session):
    delta_client = _BrokenDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})]
    )
    alert_client = _FakeAlertClient()

    sync_mailbox(db_session, delta_client, _FakeEmbedder(), alert_client, "ops@company.com", "alice@company.com")

    assert len(alert_client.sent) == 1
    assert "msg-1" in alert_client.sent[0]["subject"]


def test_sync_mailbox_advances_delta_token_after_batch(db_session):
    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Subject", "Body")},
        mailbox_new_token="new-token-123",
    )

    sync_mailbox(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com")

    state = get_sync_state(db_session, "email", "alice@company.com")
    assert state.delta_token == "new-token-123"


def test_sync_mailbox_advances_delta_token_even_after_item_failure(db_session):
    # Per the project's error-handling design, a per-item failure is "given up
    # on for this cycle" and must not block the delta token from advancing for
    # the rest of the (successful) batch.
    delta_client = _BrokenDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        mailbox_new_token="new-token-456",
    )

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com"
    )

    state = get_sync_state(db_session, "email", "alice@company.com")
    assert state.delta_token == "new-token-456"


def test_sync_mailbox_isolates_failing_item_from_succeeding_item_in_same_batch(db_session):
    delta_client = _PartiallyBrokenDeltaClient(
        failing_item_id="msg-bad",
        mailbox_items=[
            DeltaItem(item_id="msg-bad", deleted=False, raw={}),
            DeltaItem(item_id="msg-good", deleted=False, raw={}),
        ],
        messages={"msg-good": ("Good subject", "Good body")},
    )
    alert_client = _FakeAlertClient()

    sync_mailbox(db_session, delta_client, _FakeEmbedder(), alert_client, "ops@company.com", "alice@company.com")

    assert len(alert_client.sent) == 1
    assert "msg-bad" in alert_client.sent[0]["subject"]
    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-good")).scalar_one()
    assert doc.title == "Good subject"
    assert db_session.execute(select(Document).where(Document.source_item_id == "msg-bad")).scalar_one_or_none() is None


def test_sync_mailbox_does_not_leave_phantom_document_when_chunk_insert_fails_after_document_upsert(
    db_session,
):
    # Regression test for C1: _do_upsert_document sends the Document
    # INSERT ... ON CONFLICT to the session, then (in a later statement)
    # inserts the DocumentChunk rows, and only commits at the very end. If
    # the chunk insert raises (here: pgvector rejects a wrong-dimension
    # embedding) *after* the Document statement was already executed but
    # *before* that call's own commit, the pending Document write must not
    # survive -- otherwise it gets silently flushed by whichever commit
    # happens next (here: msg-good's own successful upsert), leaving a
    # phantom, unsearchable, never-retried Document row for msg-bad.
    delta_client = _FakeDeltaClient(
        mailbox_items=[
            DeltaItem(item_id="msg-bad", deleted=False, raw={}),
            DeltaItem(item_id="msg-good", deleted=False, raw={}),
        ],
        messages={
            "msg-bad": ("Bad subject", "BADDIM body content that will fail to embed correctly"),
            "msg-good": ("Good subject", "Good body content"),
        },
    )
    embedder = _WrongDimensionEmbedder(bad_marker="BADDIM")
    alert_client = _FakeAlertClient()

    sync_mailbox(db_session, delta_client, embedder, alert_client, "ops@company.com", "alice@company.com")

    # (a) no Document row exists for the failed item -- not even a phantom
    # one with content_hash set and zero chunks.
    assert (
        db_session.execute(select(Document).where(Document.source_item_id == "msg-bad")).scalar_one_or_none()
        is None
    )
    # (b) ops was still alerted about the failure.
    assert len(alert_client.sent) == 1
    assert "msg-bad" in alert_client.sent[0]["subject"]
    # (c) the second, valid item in the same batch (and same session) is
    # still correctly created -- the rollback for msg-bad's failure did not
    # also destroy or block msg-good's work.
    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-good")).scalar_one()
    assert doc.title == "Good subject"


def test_sync_mailbox_rollback_of_later_failure_does_not_undo_earlier_committed_item(db_session):
    # Complementary ordering to the test above: here the GOOD item is
    # processed first (and commits successfully) and the BAD item fails
    # afterwards in the same batch/session. This proves that rolling back
    # the session to clean up the bad item's pending work does not also
    # revert the previous item's already-committed row -- SQLAlchemy/Postgres
    # rollback only discards the current (uncommitted) transaction state, and
    # _do_upsert_document commits per-item on success before the next item is
    # ever processed.
    delta_client = _FakeDeltaClient(
        mailbox_items=[
            DeltaItem(item_id="msg-good", deleted=False, raw={}),
            DeltaItem(item_id="msg-bad", deleted=False, raw={}),
        ],
        messages={
            "msg-good": ("Good subject", "Good body content"),
            "msg-bad": ("Bad subject", "BADDIM body content that will fail to embed correctly"),
        },
    )
    embedder = _WrongDimensionEmbedder(bad_marker="BADDIM")
    alert_client = _FakeAlertClient()

    sync_mailbox(db_session, delta_client, embedder, alert_client, "ops@company.com", "alice@company.com")

    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-good")).scalar_one()
    assert doc.title == "Good subject"
    assert (
        db_session.execute(select(Document).where(Document.source_item_id == "msg-bad")).scalar_one_or_none()
        is None
    )
    assert len(alert_client.sent) == 1
    assert "msg-bad" in alert_client.sent[0]["subject"]


def test_sync_site_isolates_failing_item_from_succeeding_item_in_same_batch(db_session, tmp_path):
    from docx import Document as DocxDocument

    docx_path = tmp_path / "mandate.docx"
    doc = DocxDocument()
    doc.add_paragraph("This mandate governs the account.")
    doc.save(docx_path)
    file_bytes = docx_path.read_bytes()

    delta_client = _PartiallyBrokenDeltaClient(
        failing_item_id="file-bad",
        site_items=[
            DeltaItem(item_id="file-bad", deleted=False, raw={"name": "bad.docx"}),
            DeltaItem(item_id="file-good", deleted=False, raw={"name": "mandate.docx"}),
        ],
        drive_files={"file-good": file_bytes},
    )
    alert_client = _FakeAlertClient()

    sync_site(db_session, delta_client, _FakeEmbedder(), alert_client, "ops@company.com", "site-1")

    assert len(alert_client.sent) == 1
    assert "file-bad" in alert_client.sent[0]["subject"]
    stored = db_session.execute(select(Document).where(Document.source_item_id == "file-good")).scalar_one()
    assert stored.title == "mandate.docx"
    assert db_session.execute(select(Document).where(Document.source_item_id == "file-bad")).scalar_one_or_none() is None


def test_sync_mailbox_does_not_advance_delta_token_when_delta_fetch_fails(db_session):
    delta_client = _DeltaFetchFailsClient()

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com"
    )

    assert get_sync_state(db_session, "email", "alice@company.com") is None


def test_sync_site_does_not_advance_delta_token_when_delta_fetch_fails(db_session):
    delta_client = _DeltaFetchFailsClient()

    sync_site(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "site-1")

    assert get_sync_state(db_session, "sharepoint_file", "site-1") is None


def test_sync_mailbox_item_failure_survives_alert_send_also_failing(db_session):
    delta_client = _BrokenDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})]
    )

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _AlwaysFailingAlertClient(), "ops@company.com", "alice@company.com"
    )


def test_sync_mailbox_delta_fetch_failure_survives_alert_send_also_failing(db_session):
    delta_client = _DeltaFetchFailsClient()

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _AlwaysFailingAlertClient(), "ops@company.com", "alice@company.com"
    )

    assert get_sync_state(db_session, "email", "alice@company.com") is None


def test_sync_mailbox_resurrects_soft_deleted_message_with_same_content_hash(db_session):
    # Regression test: a document that was previously soft-deleted (e.g. removed
    # from the mailbox) but later reappears with byte-identical content must be
    # resurrected (deleted_at cleared), not skipped as "unchanged". Skipping it
    # would leave the resurrected item permanently soft-deleted.
    text = "Subject: Portfolio question\n\nSame body"
    content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    upsert_document(
        db_session,
        source_type="email",
        source_item_id="msg-1",
        source_owner="alice@company.com",
        title="Portfolio question",
        author="alice@company.com",
        file_type="email",
        content_hash=content_hash,
        chunks=[Chunk(index=0, content="body")],
        embeddings=[[0.1] * 1024],
    )
    soft_delete_document(db_session, "email", "msg-1")

    delta_client = _FakeDeltaClient(
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Portfolio question", "Same body")},
    )

    sync_mailbox(
        db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "alice@company.com"
    )

    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-1")).scalar_one()
    assert doc.deleted_at is None


def test_sync_site_indexes_new_docx_file(db_session, tmp_path):
    from docx import Document as DocxDocument

    docx_path = tmp_path / "mandate.docx"
    doc = DocxDocument()
    doc.add_paragraph("This mandate governs the account.")
    doc.save(docx_path)
    file_bytes = docx_path.read_bytes()

    delta_client = _FakeDeltaClient(
        site_items=[DeltaItem(item_id="file-1", deleted=False, raw={"name": "mandate.docx"})],
        drive_files={"file-1": file_bytes},
    )

    sync_site(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "site-1")

    stored = db_session.execute(select(Document).where(Document.source_item_id == "file-1")).scalar_one()
    assert stored.title == "mandate.docx"
    assert stored.file_type == "docx"


def test_sync_site_skips_unsupported_file_type(db_session):
    delta_client = _FakeDeltaClient(
        site_items=[DeltaItem(item_id="file-2", deleted=False, raw={"name": "notes.txt"})],
    )

    sync_site(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com", "site-1")

    docs = db_session.execute(select(Document)).scalars().all()
    assert docs == []


def test_run_full_sync_processes_all_mailboxes_and_sites(db_session):
    delta_client = _FakeDeltaClient(
        mail_users=["alice@company.com"],
        sites=["site-1"],
        mailbox_items=[DeltaItem(item_id="msg-1", deleted=False, raw={})],
        messages={"msg-1": ("Subject", "Body")},
        site_items=[],
    )

    run_full_sync(db_session, delta_client, _FakeEmbedder(), _FakeAlertClient(), "ops@company.com")

    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-1")).scalar_one()
    assert doc is not None


def test_run_full_sync_isolates_failing_mailbox_from_remaining_sources(db_session):
    # Regression test for I1: nothing inside sync_mailbox itself protects
    # run_full_sync from an exception escaping the *whole* sync_mailbox
    # call (e.g. sync_mailbox_messages raising, or a DB error from
    # get_sync_state/update_sync_state which run outside any per-item
    # try/except). Before the fix, that would abort run_full_sync entirely
    # and silently skip every remaining mailbox -- violating the
    # "sources sync independently" design intent.
    delta_client = _SourceRaisesUnexpectedlyClient(
        mail_users=["broken@company.com", "alice@company.com"],
        sites=[],
        failing_mailbox="broken@company.com",
        mailbox_items_by_mailbox={
            "alice@company.com": [DeltaItem(item_id="msg-1", deleted=False, raw={})],
        },
        messages={"msg-1": ("Subject", "Body")},
    )
    alert_client = _FakeAlertClient()

    run_full_sync(db_session, delta_client, _FakeEmbedder(), alert_client, "ops@company.com")

    # The second mailbox's item was still indexed despite the first one's
    # sync_mailbox call raising.
    doc = db_session.execute(select(Document).where(Document.source_item_id == "msg-1")).scalar_one()
    assert doc.title == "Subject"
    # Ops was alerted about the broken mailbox too.
    assert any("broken@company.com" in sent["subject"] for sent in alert_client.sent)


def test_run_full_sync_isolates_failing_site_from_remaining_sources(db_session):
    delta_client = _SourceRaisesUnexpectedlyClient(
        mail_users=[],
        sites=["broken-site", "site-1"],
        failing_site="broken-site",
        site_items_by_site={
            "site-1": [DeltaItem(item_id="file-1", deleted=False, raw={"name": "notes.txt"})],
        },
    )
    alert_client = _FakeAlertClient()

    # site-1's only item is an unsupported file type, which is sufficient to
    # prove sync_site ran to completion for site-1 (it advances the delta
    # token even with nothing to index).
    run_full_sync(db_session, delta_client, _FakeEmbedder(), alert_client, "ops@company.com")

    assert get_sync_state(db_session, "sharepoint_file", "site-1") is not None
    assert get_sync_state(db_session, "sharepoint_file", "broken-site") is None
    assert any("broken-site" in sent["subject"] for sent in alert_client.sent)
