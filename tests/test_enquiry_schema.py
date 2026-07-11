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
