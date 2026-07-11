from datetime import date

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError
from testcontainers.postgres import PostgresContainer

from nextlvl.db.models import Account, Client, HoldingsSnapshot


def test_tables_created(engine):
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {"clients", "accounts", "holdings_snapshot", "ingestion_runs"} <= tables


def test_holdings_snapshot_unique_constraint(db_session):
    client = Client(custodian_client_id="ACC001", display_name="Jane Doe")
    db_session.add(client)
    db_session.flush()

    account = Account(
        client_id=client.client_id,
        custodian_account_id="ACC001",
        account_name="Jane Doe",
        currency="USD",
    )
    db_session.add(account)
    db_session.flush()

    db_session.add(
        HoldingsSnapshot(
            account_id=account.account_id,
            as_of_date=date(2026, 7, 6),
            instrument_id="US0378331005",
            quantity=100,
            price=190.5,
            market_value=19050.0,
        )
    )
    db_session.commit()

    db_session.add(
        HoldingsSnapshot(
            account_id=account.account_id,
            as_of_date=date(2026, 7, 6),
            instrument_id="US0378331005",
            quantity=200,
            price=190.5,
            market_value=38100.0,
        )
    )
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


def test_alembic_migration_creates_expected_tables():
    # Uses its own dedicated, function-scoped container instead of the shared
    # `postgres_container`/`engine` fixtures. Alembic's `op.create_table`
    # issues raw CREATE TABLE statements (no checkfirst), which would collide
    # with `Base.metadata.create_all()` (used by the `engine` fixture) if both
    # ran against the same database. Spinning up a fresh container here makes
    # this test order-independent.
    #
    # Uses the pgvector image (not plain postgres:16-alpine): this test runs
    # migrations to "head", which as of the content-indexing schema (0002)
    # includes `CREATE EXTENSION vector`, so the container must have the
    # extension available.
    with PostgresContainer("pgvector/pgvector:pg16", driver="psycopg") as postgres_container:
        url = postgres_container.get_connection_url()
        cfg = Config("alembic.ini")
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, "head")

        eng = create_engine(url)
        inspector = inspect(eng)
        assert {"clients", "accounts", "holdings_snapshot", "ingestion_runs"} <= set(inspector.get_table_names())
