from datetime import date

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from nextlvl.db.models import Account, Client, HoldingsSnapshot


# NOTE: this test must run before any test that uses the `engine` fixture.
# `postgres_container` is session-scoped and shared across the whole test
# module, and Alembic's `op.create_table` issues raw CREATE TABLE statements
# (no checkfirst). `Base.metadata.create_all()` (used by the `engine` fixture)
# defaults to checkfirst=True, so it is safe to run *after* this migration has
# already created the tables, but not the other way around.
def test_alembic_migration_creates_expected_tables(postgres_container):
    url = postgres_container.get_connection_url()
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    eng = create_engine(url)
    inspector = inspect(eng)
    assert {"clients", "accounts", "holdings_snapshot", "ingestion_runs"} <= set(inspector.get_table_names())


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
