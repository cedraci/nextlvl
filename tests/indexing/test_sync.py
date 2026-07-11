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
