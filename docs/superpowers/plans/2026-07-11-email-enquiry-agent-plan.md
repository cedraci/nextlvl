# Email Enquiry Agent Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** When an employee flags a client enquiry email with an Outlook category, draft a reply using a self-hosted LLM (grounded in the client's holdings data and the content index), create it as an Outlook draft for human review, and keep a full audit trail — never send automatically.

**Architecture:** Extends Phase 1 (holdings DB) and Phase 2 (content index, Graph delta client) with a new `nextlvl.agent` package: a client matcher, a retriever (holdings + hybrid content search), a local-LLM drafter, an extended Graph delta client (draft-reply creation, message lookup), an orchestrator with per-item/per-source failure isolation, and an outcome checker that later reconciles what actually happened to each draft.

**Tech Stack:** Same as Phase 1/2 — SQLAlchemy 2.0 + Alembic, PostgreSQL + pgvector, Microsoft Graph API via `httpx`/`msal`/`tenacity`, Ollama for both embeddings (existing) and generation (new, via `/api/chat`).

## Global Constraints

- No paid AI/search subscription anywhere in this phase — generation runs locally via Ollama, same as Phase 2's embeddings.
- The agent never sends an email. It only ever creates an Outlook draft reply; a human sends it.
- Every employee mailbox is watched (not a single shared enquiry mailbox).
- An email is only treated as an enquiry if it carries the trigger Outlook category (`Draft-Reply`) — no automatic classification.
- Detection/drafting runs on an hourly schedule (not real-time/webhook).
- Client identification is by matching the enquiry sender's address against `Client.email`; on no match, the agent still drafts a reply but flags it for manual confirmation rather than guessing.
- Every enquiry unconditionally retrieves both structured holdings data and a content-index search — no classification step, no agentic tool-calling loop deciding what to fetch.
- Content search is not restricted by who flagged the enquiry (no query-time ACL enforcement in this phase) — human review before send is the safety net.
- Full audit trail required: what was retrieved, the exact draft text, and (via a later check) what actually happened to the draft.
- Per-item and per-source failure isolation, "log + alert + continue," and "delta token only advances after the batch fully resolves" — same idioms established in Phases 1 and 2. Any DB write from a failed item must be rolled back before moving on (Phase 2's final-review fix — apply this from the start here, don't rediscover it).

---

### Task 1: DB schema — enquiries and enquiry_drafts

**Files:**
- Modify: `src/nextlvl/db/models.py`
- Create: `alembic/versions/0003_enquiry_agent_schema.py`
- Test: `tests/test_enquiry_schema.py`

**Interfaces:**
- Produces: `Enquiry` (id, mailbox, source_message_id, client_id nullable, status, created_at, processed_at), `EnquiryDraft` (id, enquiry_id, retrieved_holdings, retrieved_chunk_ids, draft_text, model_used, draft_message_id, outcome, outcome_checked_at, created_at).

- [ ] **Step 1: Write the failing schema test**

`tests/test_enquiry_schema.py`:
```python
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from testcontainers.postgres import PostgresContainer

from nextlvl.db.models import Client, Enquiry, EnquiryDraft


def test_tables_created(engine):
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {"enquiries", "enquiry_drafts"} <= tables


def test_enquiry_mailbox_message_uniqueness_enforced(db_session):
    db_session.add(
        Enquiry(mailbox="alice@company.com", source_message_id="msg-1", status="drafted")
    )
    db_session.commit()

    db_session.add(
        Enquiry(mailbox="alice@company.com", source_message_id="msg-1", status="drafted")
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_enquiry_client_id_is_nullable(db_session):
    enquiry = Enquiry(mailbox="alice@company.com", source_message_id="msg-2", status="no_client_match")
    db_session.add(enquiry)
    db_session.commit()

    stored = db_session.execute(select(Enquiry)).scalar_one()
    assert stored.client_id is None
    assert stored.status == "no_client_match"


def test_enquiry_draft_stores_retrieved_context_and_defaults_outcome_to_pending(db_session):
    client = Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com")
    db_session.add(client)
    db_session.flush()

    enquiry = Enquiry(
        mailbox="alice@company.com", source_message_id="msg-3", client_id=client.client_id, status="drafted"
    )
    db_session.add(enquiry)
    db_session.flush()

    draft = EnquiryDraft(
        enquiry_id=enquiry.id,
        retrieved_holdings=[{"instrument_name": "Acme Corp", "market_value": 1000.0}],
        retrieved_chunk_ids=[1, 2, 3],
        draft_text="Dear Jane, ...",
        model_used="llama3.3:70b",
        draft_message_id="draft-msg-1",
    )
    db_session.add(draft)
    db_session.commit()

    stored = db_session.execute(select(EnquiryDraft)).scalar_one()
    assert stored.retrieved_holdings == [{"instrument_name": "Acme Corp", "market_value": 1000.0}]
    assert stored.retrieved_chunk_ids == [1, 2, 3]
    assert stored.outcome == "pending"
    assert stored.outcome_checked_at is None


def test_alembic_migration_creates_expected_tables():
    # Dedicated container, same reason as tests/test_indexing_schema.py's
    # equivalent test: alembic's raw CREATE TABLE statements collide with
    # Base.metadata.create_all() (used by the shared `engine` fixture) if
    # both run against the same database.
    with PostgresContainer("pgvector/pgvector:pg16", driver="psycopg") as postgres_container:
        url = postgres_container.get_connection_url()
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")

        eng = create_engine(url)
        inspector = inspect(eng)
        assert {"enquiries", "enquiry_drafts"} <= set(inspector.get_table_names())
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_enquiry_schema.py -v`
Expected: FAIL — `ImportError: cannot import name 'Enquiry' from 'nextlvl.db.models'`

- [ ] **Step 3: Add the models**

In `src/nextlvl/db/models.py`, add these imports to the existing import block (merge with what's already there — the file already imports `Integer`, `String`, `DateTime`, `ForeignKey`, `func`, etc. from `sqlalchemy`, and `TSVECTOR` from `sqlalchemy.dialects.postgresql`):

```python
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TSVECTOR
```

Then append these two classes at the end of the file:

```python
class Enquiry(Base):
    __tablename__ = "enquiries"
    __table_args__ = (
        UniqueConstraint("mailbox", "source_message_id", name="uq_enquiries_mailbox_message_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    mailbox: Mapped[str] = mapped_column(String, nullable=False)
    source_message_id: Mapped[str] = mapped_column(String, nullable=False)
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.client_id"), nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    processed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class EnquiryDraft(Base):
    __tablename__ = "enquiry_drafts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    enquiry_id: Mapped[int] = mapped_column(ForeignKey("enquiries.id"), nullable=False)
    retrieved_holdings: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    retrieved_chunk_ids: Mapped[list[int] | None] = mapped_column(ARRAY(Integer), nullable=True)
    draft_text: Mapped[str] = mapped_column(String, nullable=False)
    model_used: Mapped[str] = mapped_column(String, nullable=False)
    draft_message_id: Mapped[str] = mapped_column(String, nullable=False)
    outcome: Mapped[str] = mapped_column(String, nullable=False, server_default="pending")
    outcome_checked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
```

- [ ] **Step 4: Write the Alembic migration**

`alembic/versions/0003_enquiry_agent_schema.py`:
```python
"""enquiry agent schema

Revision ID: 0003
Revises: 0002
Create Date: 2026-07-11
"""
from __future__ import annotations

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE enquiries (
          id                 serial PRIMARY KEY,
          mailbox            text NOT NULL,
          source_message_id  text NOT NULL,
          client_id          int REFERENCES clients(client_id),
          status             text NOT NULL,
          created_at         timestamptz NOT NULL DEFAULT now(),
          processed_at       timestamptz,
          UNIQUE (mailbox, source_message_id)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE enquiry_drafts (
          id                   serial PRIMARY KEY,
          enquiry_id           int NOT NULL REFERENCES enquiries(id),
          retrieved_holdings   jsonb,
          retrieved_chunk_ids  int[],
          draft_text           text NOT NULL,
          model_used           text NOT NULL,
          draft_message_id     text NOT NULL,
          outcome              text NOT NULL DEFAULT 'pending',
          outcome_checked_at   timestamptz,
          created_at           timestamptz NOT NULL DEFAULT now()
        )
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE enquiry_drafts")
    op.execute("DROP TABLE enquiries")
```

- [ ] **Step 5: Run tests to verify they pass**

Run: `pytest tests/test_enquiry_schema.py -v`
Expected: PASS (5 passed)

- [ ] **Step 6: Run the full suite to confirm no regression**

Run: `pytest -q`
Expected: all existing tests still pass, plus the 5 new ones.

- [ ] **Step 7: Commit**

```bash
git add src/nextlvl/db/models.py alembic/versions/0003_enquiry_agent_schema.py tests/test_enquiry_schema.py
git commit -m "feat: add enquiries/enquiry_drafts schema for the email enquiry agent"
```

---

### Task 2: Client matcher

**Files:**
- Create: `src/nextlvl/agent/__init__.py`
- Create: `src/nextlvl/agent/client_matcher.py`
- Test: `tests/agent/__init__.py`
- Test: `tests/agent/test_client_matcher.py`

**Interfaces:**
- Consumes: `Client` (from `nextlvl.db.models`).
- Produces: `match_client_by_email(session, sender_email: str) -> Client | None`.

- [ ] **Step 1: Write the failing tests**

`src/nextlvl/agent/__init__.py`: (empty file)

`tests/agent/__init__.py`: (empty file)

`tests/agent/test_client_matcher.py`:
```python
from nextlvl.agent.client_matcher import match_client_by_email
from nextlvl.db.models import Client


def test_match_client_by_email_finds_exact_match(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com"))
    db_session.commit()

    result = match_client_by_email(db_session, "jane@client.com")

    assert result is not None
    assert result.display_name == "Jane Doe"


def test_match_client_by_email_is_case_insensitive(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="Jane@Client.com"))
    db_session.commit()

    result = match_client_by_email(db_session, "jane@client.com")

    assert result is not None
    assert result.display_name == "Jane Doe"


def test_match_client_by_email_returns_none_when_no_match(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com"))
    db_session.commit()

    result = match_client_by_email(db_session, "unknown@company.com")

    assert result is None


def test_match_client_by_email_handles_clients_with_no_email_on_file(db_session):
    db_session.add(Client(custodian_client_id="C1", display_name="No Email Client", email=None))
    db_session.commit()

    result = match_client_by_email(db_session, "")

    assert result is None
```

The file should contain exactly 4 test functions: `test_match_client_by_email_finds_exact_match`, `test_match_client_by_email_is_case_insensitive`, `test_match_client_by_email_returns_none_when_no_match`, `test_match_client_by_email_handles_clients_with_no_email_on_file`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/agent/test_client_matcher.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.agent.client_matcher'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/agent/client_matcher.py`:
```python
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from nextlvl.db.models import Client


def match_client_by_email(session: Session, sender_email: str) -> Client | None:
    if not sender_email:
        return None

    stmt = select(Client).where(func.lower(Client.email) == sender_email.lower())
    return session.execute(stmt).scalar_one_or_none()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/agent/test_client_matcher.py -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/agent/__init__.py src/nextlvl/agent/client_matcher.py tests/agent/__init__.py tests/agent/test_client_matcher.py
git commit -m "feat: add sender-email-to-client matcher for the enquiry agent"
```

---

### Task 3: Retriever — holdings fetch and hybrid content search

**Files:**
- Create: `src/nextlvl/agent/retriever.py`
- Test: `tests/agent/test_retriever.py`

**Interfaces:**
- Consumes: `Client`, `Account`, `HoldingsSnapshot`, `Document`, `DocumentChunk` (from `nextlvl.db.models`); `OllamaEmbedder.embed_batch(texts: list[str]) -> list[list[float]]` (Phase 2, `nextlvl.indexing.embedder`).
- Produces: `RetrievedChunk` (frozen dataclass: `chunk_id: int, document_id: int, content: str`), `fetch_latest_holdings(session, client_id: int) -> list[HoldingsSnapshot]`, `holdings_to_dicts(snapshots: list[HoldingsSnapshot]) -> list[dict]`, `search_content(session, embedder, query_text: str, *, top_k: int = 5) -> list[RetrievedChunk]`.

- [ ] **Step 1: Write the failing tests**

`tests/agent/test_retriever.py`:
```python
from datetime import date

from nextlvl.agent.retriever import fetch_latest_holdings, holdings_to_dicts, search_content
from nextlvl.db.models import Account, Client, Document, DocumentChunk, HoldingsSnapshot


class _FakeEmbedder:
    def __init__(self, vector):
        self._vector = vector

    def embed_batch(self, texts):
        return [self._vector for _ in texts]


def _seed_client_with_accounts(db_session):
    client = Client(custodian_client_id="C1", display_name="Jane Doe", email="jane@client.com")
    db_session.add(client)
    db_session.flush()

    account = Account(client_id=client.client_id, custodian_account_id="A1", account_name="Main", currency="USD")
    db_session.add(account)
    db_session.flush()
    return client, account


def test_fetch_latest_holdings_returns_only_most_recent_date_per_account(db_session):
    client, account = _seed_client_with_accounts(db_session)

    db_session.add_all(
        [
            HoldingsSnapshot(
                account_id=account.account_id, as_of_date=date(2026, 7, 1), instrument_id="I1",
                instrument_name="Old Position", quantity=10, price=100, market_value=1000, currency="USD",
            ),
            HoldingsSnapshot(
                account_id=account.account_id, as_of_date=date(2026, 7, 10), instrument_id="I1",
                instrument_name="New Position", quantity=20, price=110, market_value=2200, currency="USD",
            ),
        ]
    )
    db_session.commit()

    result = fetch_latest_holdings(db_session, client.client_id)

    assert len(result) == 1
    assert result[0].instrument_name == "New Position"


def test_fetch_latest_holdings_returns_empty_list_for_client_with_no_holdings(db_session):
    client, _account = _seed_client_with_accounts(db_session)

    result = fetch_latest_holdings(db_session, client.client_id)

    assert result == []


def test_holdings_to_dicts_serializes_expected_fields(db_session):
    client, account = _seed_client_with_accounts(db_session)
    db_session.add(
        HoldingsSnapshot(
            account_id=account.account_id, as_of_date=date(2026, 7, 10), instrument_id="I1",
            instrument_name="Acme Corp", quantity=5, price=200, market_value=1000, currency="USD",
        )
    )
    db_session.commit()

    snapshots = fetch_latest_holdings(db_session, client.client_id)
    result = holdings_to_dicts(snapshots)

    assert result == [
        {
            "account_id": account.account_id,
            "as_of_date": "2026-07-10",
            "instrument_id": "I1",
            "instrument_name": "Acme Corp",
            "quantity": 5.0,
            "price": 200.0,
            "market_value": 1000.0,
            "currency": "USD",
        }
    ]


def test_search_content_ranks_matching_chunk_first(db_session):
    doc = Document(source_type="sharepoint_file", source_item_id="file-1", source_owner="site-1", content_hash="h1")
    db_session.add(doc)
    db_session.flush()

    db_session.add_all(
        [
            DocumentChunk(document_id=doc.id, chunk_index=0, content="mandate management fee is 1.5% per annum", embedding=[0.9] * 1024),
            DocumentChunk(document_id=doc.id, chunk_index=1, content="unrelated content about office holidays", embedding=[0.1] * 1024),
        ]
    )
    db_session.commit()

    embedder = _FakeEmbedder([0.9] * 1024)
    result = search_content(db_session, embedder, "what is the management fee", top_k=5)

    assert len(result) == 2
    assert "management fee" in result[0].content


def test_search_content_excludes_soft_deleted_documents(db_session):
    doc = Document(
        source_type="sharepoint_file", source_item_id="file-2", source_owner="site-1", content_hash="h2",
    )
    db_session.add(doc)
    db_session.flush()
    db_session.add(
        DocumentChunk(document_id=doc.id, chunk_index=0, content="deleted document content", embedding=[0.9] * 1024)
    )
    db_session.commit()

    from datetime import datetime, timezone
    doc.deleted_at = datetime.now(timezone.utc)
    db_session.commit()

    embedder = _FakeEmbedder([0.9] * 1024)
    result = search_content(db_session, embedder, "deleted document content", top_k=5)

    assert result == []


def test_search_content_returns_empty_list_when_index_is_empty(db_session):
    embedder = _FakeEmbedder([0.5] * 1024)

    result = search_content(db_session, embedder, "anything", top_k=5)

    assert result == []
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/agent/test_retriever.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.agent.retriever'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/agent/retriever.py`:
```python
from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from nextlvl.db.models import Account, Document, DocumentChunk, HoldingsSnapshot

DEFAULT_TOP_K = 5


@dataclass(frozen=True)
class RetrievedChunk:
    chunk_id: int
    document_id: int
    content: str


def fetch_latest_holdings(session: Session, client_id: int) -> list[HoldingsSnapshot]:
    latest_date_subq = (
        select(
            HoldingsSnapshot.account_id,
            func.max(HoldingsSnapshot.as_of_date).label("max_date"),
        )
        .group_by(HoldingsSnapshot.account_id)
        .subquery()
    )

    stmt = (
        select(HoldingsSnapshot)
        .join(Account, Account.account_id == HoldingsSnapshot.account_id)
        .join(
            latest_date_subq,
            (latest_date_subq.c.account_id == HoldingsSnapshot.account_id)
            & (latest_date_subq.c.max_date == HoldingsSnapshot.as_of_date),
        )
        .where(Account.client_id == client_id)
    )
    return list(session.execute(stmt).scalars().all())


def holdings_to_dicts(snapshots: list[HoldingsSnapshot]) -> list[dict]:
    return [
        {
            "account_id": s.account_id,
            "as_of_date": s.as_of_date.isoformat(),
            "instrument_id": s.instrument_id,
            "instrument_name": s.instrument_name,
            "quantity": float(s.quantity),
            "price": float(s.price),
            "market_value": float(s.market_value),
            "currency": s.currency,
        }
        for s in snapshots
    ]


def search_content(
    session: Session, embedder, query_text: str, *, top_k: int = DEFAULT_TOP_K
) -> list[RetrievedChunk]:
    [query_embedding] = embedder.embed_batch([query_text])

    vector_score = 1 - DocumentChunk.embedding.cosine_distance(query_embedding)
    text_score = func.ts_rank_cd(DocumentChunk.content_tsv, func.plainto_tsquery("english", query_text))
    combined_score = (vector_score + text_score).label("combined_score")

    stmt = (
        select(DocumentChunk.id, DocumentChunk.document_id, DocumentChunk.content)
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(Document.deleted_at.is_(None))
        .order_by(combined_score.desc())
        .limit(top_k)
    )
    rows = session.execute(stmt).all()
    return [RetrievedChunk(chunk_id=r.id, document_id=r.document_id, content=r.content) for r in rows]
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/agent/test_retriever.py -v`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/agent/retriever.py tests/agent/test_retriever.py
git commit -m "feat: add holdings fetch and hybrid content search retriever"
```

---

### Task 4: Ollama drafter (local LLM client for reply generation)

**Files:**
- Create: `src/nextlvl/agent/drafter.py`
- Test: `tests/agent/test_drafter.py`

**Interfaces:**
- Produces: `DraftingError(Exception)`, `OllamaDrafter(model: str, *, base_url: str = "http://localhost:11434", http_client: httpx.Client | None = None)` with public attribute `.model` and method `.draft_reply(*, system_prompt: str, user_prompt: str) -> str`.

**Note:** mirrors `nextlvl.indexing.embedder.OllamaEmbedder`'s retry/mocking idiom exactly, but calls Ollama's `/api/chat` endpoint (generation) instead of `/api/embed`. Tests use `httpx.MockTransport` — no real Ollama/GPU dependency.

- [ ] **Step 1: Write the failing tests**

`tests/agent/test_drafter.py`:
```python
import json

import httpx
import pytest

from nextlvl.agent.drafter import DraftingError, OllamaDrafter


def _drafter_with_transport(transport: httpx.MockTransport) -> OllamaDrafter:
    http_client = httpx.Client(base_url="http://localhost:11434", transport=transport)
    return OllamaDrafter(model="llama3.3:70b", http_client=http_client)


def test_draft_reply_returns_assistant_content():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured["body"] = body
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "Dear client, thank you for your enquiry."}},
        )

    drafter = _drafter_with_transport(httpx.MockTransport(handler))
    result = drafter.draft_reply(system_prompt="You are a helpful assistant.", user_prompt="What is my balance?")

    assert result == "Dear client, thank you for your enquiry."
    assert captured["body"]["model"] == "llama3.3:70b"
    assert captured["body"]["messages"] == [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "What is my balance?"},
    ]
    assert captured["body"]["stream"] is False


def test_draft_reply_exposes_model_name():
    drafter = OllamaDrafter(model="llama3.3:70b")

    assert drafter.model == "llama3.3:70b"


def test_draft_reply_raises_on_empty_content():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"message": {"role": "assistant", "content": ""}})

    drafter = _drafter_with_transport(httpx.MockTransport(handler))

    with pytest.raises(DraftingError, match="empty draft"):
        drafter.draft_reply(system_prompt="sys", user_prompt="user")


def test_draft_reply_retries_on_transient_5xx():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] < 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "Recovered reply."}})

    drafter = _drafter_with_transport(httpx.MockTransport(handler))
    result = drafter.draft_reply(system_prompt="sys", user_prompt="user")

    assert result == "Recovered reply."
    assert call_count["n"] == 2


def test_draft_reply_does_not_retry_on_non_retryable_4xx():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(404)

    drafter = _drafter_with_transport(httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        drafter.draft_reply(system_prompt="sys", user_prompt="user")

    assert call_count["n"] == 1
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/agent/test_drafter.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.agent.drafter'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/agent/drafter.py`:
```python
from __future__ import annotations

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


class DraftingError(Exception):
    pass


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


draft_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=5),
    reraise=True,
)


class OllamaDrafter:
    def __init__(
        self,
        model: str,
        *,
        base_url: str = "http://localhost:11434",
        http_client: httpx.Client | None = None,
    ) -> None:
        self.model = model
        self._http = http_client or httpx.Client(base_url=base_url, timeout=120.0)

    @draft_retry
    def draft_reply(self, *, system_prompt: str, user_prompt: str) -> str:
        response = self._http.post(
            "/api/chat",
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "stream": False,
            },
        )
        response.raise_for_status()

        content = response.json().get("message", {}).get("content", "")
        if not content.strip():
            raise DraftingError("Ollama returned an empty draft")
        return content
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/agent/test_drafter.py -v`
Expected: PASS (5 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/agent/drafter.py tests/agent/test_drafter.py
git commit -m "feat: add Ollama drafter client for reply generation"
```

---

### Task 5: Graph delta client — draft-reply creation and message lookup

**Files:**
- Modify: `src/nextlvl/indexing/graph_delta_client.py`
- Test: `tests/indexing/test_graph_delta_client.py`

**Interfaces:**
- Produces (new methods on the existing `GraphDeltaClient`): `create_draft_reply(mailbox: str, message_id: str, body_text: str) -> str` (returns the created draft's message id), `get_message(mailbox: str, message_id: str) -> dict | None` (returns `None` on a 404), `find_sent_message_in_conversation(mailbox: str, conversation_id: str, sent_after: datetime) -> dict | None`.

**Note on msal test mocking:** this file's tests already have a working `mock_token` fixture (mocks both `msal.ConfidentialClientApplication.acquire_token_for_client` and `msal.authority.tenant_discovery`) — reuse it as-is for these new tests, don't re-derive it.

- [ ] **Step 1: Write the failing tests**

Add these tests to the existing `tests/indexing/test_graph_delta_client.py` (append after the existing tests, don't remove anything):

```python
from datetime import datetime, timezone


def test_create_draft_reply_creates_then_patches_body(mock_token):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "POST" and request.url.path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "draft-msg-1"})
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": "draft-msg-1"})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    client = _client_with_transport(httpx.MockTransport(handler))
    draft_id = client.create_draft_reply("alice@company.com", "msg-1", "Thanks for reaching out.")

    assert draft_id == "draft-msg-1"
    assert calls[0][0] == "POST"
    assert calls[0][1].endswith("/users/alice@company.com/messages/msg-1/createReply")
    assert calls[1][0] == "PATCH"
    assert calls[1][1].endswith("/users/alice@company.com/messages/draft-msg-1")


def test_get_message_returns_payload_when_found(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"id": "msg-1", "isDraft": True, "conversationId": "conv-1", "body": {"content": "hi"}}
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.get_message("alice@company.com", "msg-1")

    assert result == {"id": "msg-1", "isDraft": True, "conversationId": "conv-1", "body": {"content": "hi"}}


def test_get_message_returns_none_on_404(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "not found"}})

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.get_message("alice@company.com", "missing-msg")

    assert result is None


def test_find_sent_message_in_conversation_returns_first_match(mock_token):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={"value": [{"id": "sent-1", "body": {"content": "Sent reply text"}, "sentDateTime": "2026-07-11T10:00:00Z"}]},
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.find_sent_message_in_conversation(
        "alice@company.com", "conv-1", datetime(2026, 7, 11, tzinfo=timezone.utc)
    )

    assert result == {"id": "sent-1", "body": {"content": "Sent reply text"}, "sentDateTime": "2026-07-11T10:00:00Z"}
    assert "conv-1" in captured["url"]
    assert "sentitems" in captured["url"]


def test_find_sent_message_in_conversation_returns_none_when_no_match(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": []})

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.find_sent_message_in_conversation(
        "alice@company.com", "conv-1", datetime(2026, 7, 11, tzinfo=timezone.utc)
    )

    assert result is None
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/indexing/test_graph_delta_client.py -v`
Expected: FAIL — `AttributeError: 'GraphDeltaClient' object has no attribute 'create_draft_reply'`

- [ ] **Step 3: Write the implementation**

In `src/nextlvl/indexing/graph_delta_client.py`, change the top import line from:
```python
from dataclasses import dataclass
```
to:
```python
from dataclasses import dataclass
from datetime import datetime, timezone
```

Then add these three methods to the `GraphDeltaClient` class, after `download_drive_item_content`:

```python
    def create_draft_reply(self, mailbox: str, message_id: str, body_text: str) -> str:
        reply = self._request(
            "POST", f"/users/{mailbox}/messages/{message_id}/createReply"
        ).json()
        draft_id = reply["id"]
        self._request(
            "PATCH",
            f"/users/{mailbox}/messages/{draft_id}",
            json={"body": {"contentType": "Text", "content": body_text}},
        )
        return draft_id

    def get_message(self, mailbox: str, message_id: str) -> dict | None:
        try:
            response = self._request(
                "GET",
                f"/users/{mailbox}/messages/{message_id}",
                params={"$select": "id,isDraft,conversationId,body"},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        return response.json()

    def find_sent_message_in_conversation(
        self, mailbox: str, conversation_id: str, sent_after: datetime
    ) -> dict | None:
        sent_after_iso = sent_after.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        response = self._request(
            "GET",
            f"/users/{mailbox}/mailFolders/sentitems/messages",
            params={
                "$filter": f"conversationId eq '{conversation_id}' and sentDateTime ge {sent_after_iso}",
                "$select": "id,body,sentDateTime",
                "$orderby": "sentDateTime asc",
                "$top": "1",
            },
        )
        messages = response.json().get("value", [])
        return messages[0] if messages else None
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/indexing/test_graph_delta_client.py -v`
Expected: PASS (16 passed — 11 existing + 5 new)

- [ ] **Step 5: Run the full suite to confirm no regression**

Run: `pytest -q`
Expected: all tests pass.

- [ ] **Step 6: Commit**

```bash
git add src/nextlvl/indexing/graph_delta_client.py tests/indexing/test_graph_delta_client.py
git commit -m "feat: add draft-reply creation and message lookup to Graph delta client"
```

---

### Task 6: Enquiry audit loader

**Files:**
- Create: `src/nextlvl/agent/loader.py`
- Test: `tests/agent/test_loader.py`

**Interfaces:**
- Consumes: `Enquiry`, `EnquiryDraft` (Task 1).
- Produces: `get_existing_enquiry(session, mailbox: str, source_message_id: str) -> Enquiry | None`, `record_enquiry_and_draft(session, *, mailbox: str, source_message_id: str, client_id: int | None, status: str, retrieved_holdings: list[dict], retrieved_chunk_ids: list[int], draft_text: str, model_used: str, draft_message_id: str) -> tuple[int, int]` (returns `(enquiry_id, draft_id)`), `get_pending_drafts(session) -> list[EnquiryDraft]`, `update_draft_outcome(session, draft_id: int, *, outcome: str) -> None`.

**Note:** `sync_state` (delta token tracking for the category poll) is NOT duplicated here — the orchestrator (Task 7) reuses `nextlvl.indexing.loader.get_sync_state`/`update_sync_state` directly with `source_type="enquiry_flag"`, since that table and those functions are already generic across source types.

**Design note on why the Enquiry and its Draft are written atomically in one function:** in the orchestrator (Task 7), a real Outlook draft is always created via `GraphDeltaClient.create_draft_reply` BEFORE anything is persisted to the database. If the `Enquiry` row and the `EnquiryDraft` row were written via two separate functions with two separate commits, a failure between them would leave an `Enquiry` row marked `drafted` with no accompanying `EnquiryDraft` audit record — even though a real draft now exists in the employee's mailbox. `record_enquiry_and_draft` writes both rows in a single transaction with one commit, so either both exist or neither does; there is no split-commit window for a caller to observe or accidentally leave behind a half-written audit trail.

- [ ] **Step 1: Write the failing tests**

`tests/agent/test_loader.py`:
```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/agent/test_loader.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.agent.loader'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/agent/loader.py`:
```python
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
    draft.outcome = outcome
    draft.outcome_checked_at = datetime.now(timezone.utc)
    session.commit()
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/agent/test_loader.py -v`
Expected: PASS (5 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/agent/loader.py tests/agent/test_loader.py
git commit -m "feat: add enquiry/draft audit persistence loader"
```

---

### Task 7: Enquiry orchestrator

**Files:**
- Create: `src/nextlvl/agent/enquiry_orchestrator.py`
- Test: `tests/agent/test_enquiry_orchestrator.py`

**Interfaces:**
- Consumes: `match_client_by_email` (Task 2); `fetch_latest_holdings`, `holdings_to_dicts`, `search_content`, `RetrievedChunk` (Task 3); `OllamaDrafter.draft_reply` (Task 4); `GraphDeltaClient.sync_mailbox_messages`, `.download_message`, `.create_draft_reply`, `DeltaItem` (Task 5, Phase 2); `get_existing_enquiry`, `record_enquiry_and_draft` (Task 6); `get_sync_state`, `update_sync_state` (Phase 2, `nextlvl.indexing.loader`); `GraphClient.send_mail` (Phase 1, reused for ops alerting only).
- Produces: `TRIGGER_CATEGORY: str` (module constant), `sync_enquiries_for_mailbox(session, delta_client, embedder, drafter, alert_client, ops_alert_email, mailbox: str) -> None`, `run_full_enquiry_sync(session, delta_client, embedder, drafter, alert_client, ops_alert_email) -> None`.

- [ ] **Step 1: Write the failing tests**

`tests/agent/test_enquiry_orchestrator.py`:
```python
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
    assert db_session.execute(select(Enquiry)).scalars().all() == []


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

    # msg-1's record_enquiry_and_draft call makes the first commit() call in
    # this batch -- fail exactly that one so both its Enquiry and EnquiryDraft
    # inserts are flushed (pending) but never committed.
    flaky = _FlakyRecordSession(db_session, fail_on_call=1)
    delta_client = _FakeDeltaClient(
        mailbox_items=[_flagged_item("msg-1", "jane@client.com"), _flagged_item("msg-2", "jane@client.com")],
        messages={"msg-1": ("Subject 1", "Body 1"), "msg-2": ("Subject 2", "Body 2")},
    )
    alert_client = _FakeAlertClient()

    sync_enquiries_for_mailbox(
        flaky, delta_client, _FakeEmbedder(), _FakeDrafter(), alert_client,
        "ops@company.com", "alice@company.com",
    )

    # Neither row for msg-1 survives -- both were pending in the same
    # transaction and both were discarded together by the rollback.
    assert db_session.execute(
        select(Enquiry).where(Enquiry.source_message_id == "msg-1")
    ).scalar_one_or_none() is None
    assert db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.draft_message_id == "draft-msg-1")
    ).scalar_one_or_none() is None

    # msg-2 must still be processed correctly -- the rollback for msg-1's
    # failure must not affect or block a sibling item in the same batch.
    enquiry_2 = db_session.execute(select(Enquiry).where(Enquiry.source_message_id == "msg-2")).scalar_one()
    draft_2 = db_session.execute(
        select(EnquiryDraft).where(EnquiryDraft.enquiry_id == enquiry_2.id)
    ).scalar_one()
    assert draft_2.draft_message_id == "draft-msg-2"

    assert len(alert_client.sent) == 1
    assert "msg-1" in alert_client.sent[0]["subject"]

    assert len(alert_client.sent) == 1
    assert "msg-1" in alert_client.sent[0]["subject"]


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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/agent/test_enquiry_orchestrator.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.agent.enquiry_orchestrator'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/agent/enquiry_orchestrator.py`:
```python
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from nextlvl.agent.client_matcher import match_client_by_email
from nextlvl.agent.loader import get_existing_enquiry, record_enquiry_and_draft
from nextlvl.agent.retriever import fetch_latest_holdings, holdings_to_dicts, search_content
from nextlvl.indexing.loader import get_sync_state, update_sync_state

logger = logging.getLogger(__name__)

TRIGGER_CATEGORY = "Draft-Reply"

DRAFT_SYSTEM_PROMPT = (
    "You are drafting an email reply on behalf of an asset management company "
    "employee, to a client enquiry. Write a professional, concise reply using "
    "only the holdings data and document excerpts provided below. Do not "
    "invent figures, account details, or facts that are not present in the "
    "provided context. If the context is insufficient to fully answer the "
    "enquiry, say so plainly rather than guessing. This draft will be "
    "reviewed by a human employee before being sent -- it is not sent "
    "automatically."
)

NO_CLIENT_MATCH_NOTE = (
    "NOTE FOR REVIEWER: I could not identify which client sent this enquiry "
    "from their email address. Please confirm the client's identity before "
    "sending this reply.\n\n"
)


def run_full_enquiry_sync(session, delta_client, embedder, drafter, alert_client, ops_alert_email) -> None:
    for mailbox in delta_client.list_mail_users():
        try:
            sync_enquiries_for_mailbox(
                session, delta_client, embedder, drafter, alert_client, ops_alert_email, mailbox
            )
        except Exception as exc:
            session.rollback()
            logger.exception("Failed to sync enquiries for mailbox %s", mailbox)
            try:
                alert_client.send_mail(
                    to=ops_alert_email,
                    subject=f"Enquiry agent: failed to sync mailbox {mailbox}",
                    body=f"Could not process enquiries for mailbox {mailbox}:\n{exc}",
                )
            except Exception:
                logger.exception("Failed to send ops alert for mailbox %s", mailbox)


def sync_enquiries_for_mailbox(
    session: Session, delta_client, embedder, drafter, alert_client, ops_alert_email: str, mailbox: str
) -> None:
    state = get_sync_state(session, "enquiry_flag", mailbox)
    delta_token = state.delta_token if state else None

    try:
        items, new_delta_token = delta_client.sync_mailbox_messages(mailbox, delta_token)
    except Exception as exc:
        logger.exception("Failed to fetch enquiry delta for %s", mailbox)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Enquiry agent: failed to sync mailbox {mailbox}",
                body=f"Could not fetch changes for mailbox {mailbox}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for enquiry delta fetch %s", mailbox)
        return

    for item in items:
        _process_enquiry_item(session, delta_client, embedder, drafter, alert_client, ops_alert_email, mailbox, item)

    update_sync_state(
        session, source_type="enquiry_flag", source_owner=mailbox, delta_token=new_delta_token, status="success"
    )


def _process_enquiry_item(session, delta_client, embedder, drafter, alert_client, ops_alert_email, mailbox, item) -> None:
    try:
        if item.deleted:
            return

        categories = item.raw.get("categories", [])
        if TRIGGER_CATEGORY not in categories:
            return

        if get_existing_enquiry(session, mailbox, item.item_id) is not None:
            return

        sender_email = item.raw.get("from", {}).get("emailAddress", {}).get("address", "")
        client = match_client_by_email(session, sender_email)

        holdings_dicts: list[dict] = []
        if client is not None:
            snapshots = fetch_latest_holdings(session, client.client_id)
            holdings_dicts = holdings_to_dicts(snapshots)

        subject, body = delta_client.download_message(mailbox, item.item_id)
        enquiry_text = f"Subject: {subject}\n\n{body}"

        chunks = search_content(session, embedder, enquiry_text)

        user_prompt = _build_user_prompt(enquiry_text, client, holdings_dicts, chunks)
        draft_text = drafter.draft_reply(system_prompt=DRAFT_SYSTEM_PROMPT, user_prompt=user_prompt)

        if client is None:
            draft_text = NO_CLIENT_MATCH_NOTE + draft_text

        draft_message_id = delta_client.create_draft_reply(mailbox, item.item_id, draft_text)

        record_enquiry_and_draft(
            session,
            mailbox=mailbox,
            source_message_id=item.item_id,
            client_id=client.client_id if client is not None else None,
            status="drafted" if client is not None else "no_client_match",
            retrieved_holdings=holdings_dicts,
            retrieved_chunk_ids=[c.chunk_id for c in chunks],
            draft_text=draft_text,
            model_used=drafter.model,
            draft_message_id=draft_message_id,
        )
    except Exception as exc:
        session.rollback()
        logger.exception("Failed to process enquiry %s in %s", item.item_id, mailbox)
        try:
            alert_client.send_mail(
                to=ops_alert_email,
                subject=f"Enquiry agent: failed to draft reply for {item.item_id}",
                body=f"Mailbox {mailbox}, message {item.item_id}:\n{exc}",
            )
        except Exception:
            logger.exception("Failed to send ops alert for enquiry %s", item.item_id)


def _build_user_prompt(enquiry_text: str, client, holdings_dicts: list[dict], chunks: list) -> str:
    parts = [f"Client enquiry:\n{enquiry_text}", ""]

    if client is not None:
        parts.append(f"Client: {client.display_name}")
    else:
        parts.append("Client: could not be identified from the sender's email address.")
    parts.append("")

    if holdings_dicts:
        parts.append("Current holdings:")
        for h in holdings_dicts:
            parts.append(
                f"- {h['instrument_name']} ({h['instrument_id']}): "
                f"{h['quantity']} units @ {h['price']} {h['currency']}, "
                f"market value {h['market_value']} {h['currency']} as of {h['as_of_date']}"
            )
    else:
        parts.append("Current holdings: no holdings data available.")
    parts.append("")

    if chunks:
        parts.append("Relevant document excerpts:")
        for chunk in chunks:
            parts.append(f"- {chunk.content}")
    else:
        parts.append("Relevant document excerpts: none found.")

    return "\n".join(parts)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/agent/test_enquiry_orchestrator.py -v`
Expected: PASS (8 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/agent/enquiry_orchestrator.py tests/agent/test_enquiry_orchestrator.py
git commit -m "feat: add enquiry sync orchestrator with per-item and per-mailbox isolation"
```

---

### Task 8: Outcome checker

**Files:**
- Create: `src/nextlvl/agent/outcome_checker.py`
- Test: `tests/agent/test_outcome_checker.py`

**Interfaces:**
- Consumes: `get_pending_drafts`, `update_draft_outcome` (Task 6); `GraphDeltaClient.get_message`, `.find_sent_message_in_conversation` (Task 5); `Enquiry` (Task 1).
- Produces: `check_pending_outcomes(session, delta_client) -> None`.

- [ ] **Step 1: Write the failing tests**

`tests/agent/test_outcome_checker.py`:
```python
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
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/agent/test_outcome_checker.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.agent.outcome_checker'`

- [ ] **Step 3: Write the implementation**

`src/nextlvl/agent/outcome_checker.py`:
```python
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


def _resolve_outcome_from_message(session: Session, draft, message: dict) -> None:
    sent_body = message.get("body", {}).get("content", "")
    outcome = "sent" if sent_body.strip() == draft.draft_text.strip() else "edited_and_sent"
    update_draft_outcome(session, draft.id, outcome=outcome)
```

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/agent/test_outcome_checker.py -v`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/agent/outcome_checker.py tests/agent/test_outcome_checker.py
git commit -m "feat: add outcome checker for previously-created drafts"
```

---

### Task 9: CLI entrypoint, config, and deployment docs

**Files:**
- Modify: `src/nextlvl/config.py` (add `ollama_drafting_model` field)
- Modify: `tests/test_config.py` (extend for the new field)
- Modify: `pyproject.toml` (add `nextlvl-agent` console script)
- Create: `src/nextlvl/agent_cli.py`
- Test: `tests/agent/test_agent_cli.py`
- Modify: `.env.example` (add `OLLAMA_DRAFTING_MODEL`)
- Modify: `README.md` (document the enquiry agent, the `Draft-Reply` category convention, model choice)

**Interfaces:**
- Consumes: `make_session_factory` (Phase 1); `GraphClient` (Phase 1); `OllamaEmbedder` (Phase 2); `GraphDeltaClient` (Phase 2, extended in Task 5); `OllamaDrafter` (Task 4); `run_full_enquiry_sync` (Task 7); `check_pending_outcomes` (Task 8).
- Produces: `main() -> None`, console script `nextlvl-agent`; extended `Settings` with `ollama_drafting_model: str`.

- [ ] **Step 1: Extend Settings**

In `src/nextlvl/config.py`, add `ollama_drafting_model: str` to the `Settings` dataclass (after `ollama_embedding_model`), and add `ollama_drafting_model=_require_env("OLLAMA_DRAFTING_MODEL"),` to `from_env` (after the `ollama_embedding_model=...` line).

- [ ] **Step 2: Write the failing config test**

In `tests/test_config.py`, add `"OLLAMA_DRAFTING_MODEL": "llama3.3:70b",` to the `REQUIRED_VARS` dict, and add this assertion to `test_from_env_builds_settings`:
```python
    assert settings.ollama_drafting_model == REQUIRED_VARS["OLLAMA_DRAFTING_MODEL"]
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/test_config.py -v`
Expected: FAIL — `RuntimeError: Missing required environment variable: OLLAMA_DRAFTING_MODEL`

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_config.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Check for other `Settings(...)` construction sites**

Search the repo for `Settings(` (direct construction, not `.from_env()`) — `tests/test_cli.py` and `tests/indexing/test_indexing_cli.py` both build a `fake_settings` fixture this way. Add `ollama_drafting_model="llama3.3:70b",` to both fixtures so they still construct a valid `Settings` instance with the new required field.

- [ ] **Step 6: Write the failing CLI test**

`tests/agent/test_agent_cli.py`:
```python
import pytest

from nextlvl import agent_cli
from nextlvl.config import Settings


@pytest.fixture()
def fake_settings():
    return Settings(
        database_url="postgresql://x",
        graph_tenant_id="t",
        graph_client_id="c",
        graph_client_secret="s",
        custodian_mailbox="custodian@company.com",
        ops_alert_email="ops@company.com",
        ollama_embedding_model="mxbai-embed-large",
        ollama_drafting_model="llama3.3:70b",
        alert_sender_mailbox="alerts@company.com",
        ollama_base_url="http://localhost:11434",
    )


class FakeSessionContext:
    def __enter__(self):
        return object()

    def __exit__(self, *exc):
        return False


def test_main_wires_settings_into_run_full_enquiry_sync(monkeypatch, fake_settings):
    captured = {}

    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: fake_settings))
    monkeypatch.setattr(agent_cli, "make_session_factory", lambda url: (lambda: FakeSessionContext()))

    def fake_graph_delta_client(**kwargs):
        captured["delta_client_kwargs"] = kwargs
        return object()

    def fake_ollama_embedder(**kwargs):
        captured["embedder_kwargs"] = kwargs
        return object()

    def fake_ollama_drafter(**kwargs):
        captured["drafter_kwargs"] = kwargs
        return object()

    def fake_graph_client(**kwargs):
        captured["alert_client_kwargs"] = kwargs
        return object()

    monkeypatch.setattr(agent_cli, "GraphDeltaClient", fake_graph_delta_client)
    monkeypatch.setattr(agent_cli, "OllamaEmbedder", fake_ollama_embedder)
    monkeypatch.setattr(agent_cli, "OllamaDrafter", fake_ollama_drafter)
    monkeypatch.setattr(agent_cli, "GraphClient", fake_graph_client)

    def fake_run_full_enquiry_sync(session, delta_client, embedder, drafter, alert_client, ops_alert_email):
        captured["ops_alert_email"] = ops_alert_email

    def fake_check_pending_outcomes(session, delta_client):
        captured["outcome_check_ran"] = True

    monkeypatch.setattr(agent_cli, "run_full_enquiry_sync", fake_run_full_enquiry_sync)
    monkeypatch.setattr(agent_cli, "check_pending_outcomes", fake_check_pending_outcomes)

    agent_cli.main()

    assert captured["ops_alert_email"] == "ops@company.com"
    assert captured["outcome_check_ran"] is True
    assert captured["drafter_kwargs"] == {"model": "llama3.3:70b", "base_url": "http://localhost:11434"}
    assert captured["embedder_kwargs"] == {"model": "mxbai-embed-large", "base_url": "http://localhost:11434"}
    assert captured["delta_client_kwargs"] == {"tenant_id": "t", "client_id": "c", "client_secret": "s"}
    assert captured["alert_client_kwargs"] == {
        "tenant_id": "t", "client_id": "c", "client_secret": "s", "mailbox": "alerts@company.com",
    }
```

- [ ] **Step 7: Run test to verify it fails**

Run: `pytest tests/agent/test_agent_cli.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.agent_cli'`

- [ ] **Step 8: Write the CLI implementation**

`src/nextlvl/agent_cli.py`:
```python
from __future__ import annotations

import logging

from nextlvl.agent.drafter import OllamaDrafter
from nextlvl.agent.enquiry_orchestrator import run_full_enquiry_sync
from nextlvl.agent.outcome_checker import check_pending_outcomes
from nextlvl.config import Settings
from nextlvl.db.session import make_session_factory
from nextlvl.graph_client import GraphClient
from nextlvl.indexing.embedder import OllamaEmbedder
from nextlvl.indexing.graph_delta_client import GraphDeltaClient

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main() -> None:
    settings = Settings.from_env()
    session_factory = make_session_factory(settings.database_url)

    delta_client = GraphDeltaClient(
        tenant_id=settings.graph_tenant_id,
        client_id=settings.graph_client_id,
        client_secret=settings.graph_client_secret,
    )
    embedder = OllamaEmbedder(
        model=settings.ollama_embedding_model, base_url=settings.ollama_base_url
    )
    drafter = OllamaDrafter(
        model=settings.ollama_drafting_model, base_url=settings.ollama_base_url
    )
    alert_client = GraphClient(
        tenant_id=settings.graph_tenant_id,
        client_id=settings.graph_client_id,
        client_secret=settings.graph_client_secret,
        mailbox=settings.alert_sender_mailbox,
    )

    with session_factory() as session:
        run_full_enquiry_sync(
            session, delta_client, embedder, drafter, alert_client, settings.ops_alert_email
        )
        check_pending_outcomes(session, delta_client)
        logger.info("Enquiry agent sync completed")


if __name__ == "__main__":
    main()
```

- [ ] **Step 9: Run test to verify it passes**

Run: `pytest tests/agent/test_agent_cli.py -v`
Expected: PASS (1 passed)

- [ ] **Step 10: Add the console script and new env var**

Add to `pyproject.toml` under `[project.scripts]`:
```toml
nextlvl-agent = "nextlvl.agent_cli:main"
```

Add to `.env.example`:
```
OLLAMA_DRAFTING_MODEL=llama3.3:70b
```

- [ ] **Step 11: Update README.md**

Add a new section to `README.md`, after the existing "Running the content indexing pipeline" section:
```markdown
## Running the email enquiry agent

### Prerequisites

- Everything the content indexing pipeline needs (Ollama, Tesseract, pgvector),
  plus a larger local model pulled for drafting replies:
  ```bash
  ollama pull llama3.3:70b
  ```
  This is a 70B-class model — it needs a GPU with at least ~40GB of VRAM to
  run at a reasonable quantization. If your hardware is smaller, a lighter
  model (e.g. a 14B or 32B-class instruction-tuned model) can be substituted
  by changing `OLLAMA_DRAFTING_MODEL` — no code change required.

### How employees flag an enquiry

Apply the `Draft-Reply` category to any email (in your own mailbox) that
needs an AI-drafted reply. The agent checks every employee mailbox hourly;
flagged emails get a draft reply created directly in your Drafts folder,
threaded to the original message. **Review it before sending — it is never
sent automatically.** If the agent couldn't tell which client the enquiry
was from, the draft will say so at the top.

### Running

```bash
alembic upgrade head   # applies the enquiries/enquiry_drafts schema
nextlvl-agent           # checks flagged emails, drafts replies, and reconciles prior drafts' outcomes
```

### Scheduled deployment

Same pattern as the other two pipelines — add an hourly cron entry or Azure
Function timer trigger calling `nextlvl-agent`.
```

- [ ] **Step 12: Run the full suite to confirm no regression**

Run: `pytest -q`
Expected: all tests pass (Phase 1 + Phase 2 + this phase's new tests).

- [ ] **Step 13: Commit**

```bash
git add src/nextlvl/config.py tests/test_config.py tests/test_cli.py tests/indexing/test_indexing_cli.py src/nextlvl/agent_cli.py tests/agent/test_agent_cli.py pyproject.toml .env.example README.md
git commit -m "feat: add email enquiry agent CLI entrypoint, config, and deployment docs"
```

---

## Post-plan note

This completes Phase 3. Employees can now get AI-drafted replies to flagged
client enquiries, grounded in both structured holdings data and the content
index, always as a human-reviewed Outlook draft. Phase 4 (if pursued) would
refine the human review/send workflow itself — this plan only establishes
"draft lands in Drafts, employee reviews and sends," which was already the
full extent of Phase 3's scope.
