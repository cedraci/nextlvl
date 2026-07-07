# Data Foundation Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build the PostgreSQL data foundation and a daily ingestion pipeline that loads custodian holdings export files (delivered as email attachments) into a client/account/holdings-history schema, with idempotent re-runs, transactional loads, retry-with-backoff on transient errors, and ops alerting on failures.

**Architecture:** A single installable Python package (`nextlvl`) with a CLI entrypoint run on a daily schedule (Azure VM cron or Azure Function timer trigger, wired outside this plan). Each run authenticates to Microsoft Graph API, fetches new mailbox attachments, parses them, validates them, and loads them into PostgreSQL inside one transaction per file, recording every attempt in an ingestion log.

**Tech Stack:** Python 3.11+, SQLAlchemy 2.0, Alembic, psycopg3, pandas, openpyxl, msal, httpx, tenacity, python-dotenv, pytest, testcontainers (Postgres).

## Global Constraints

- PostgreSQL only for this phase — no SQLite fallback (medium-scale deployment per spec).
- One custodian, CSV/Excel format only — no multi-custodian adapter pattern yet.
- Holdings/positions only — no transactions or performance-return calculations yet.
- Full daily history is retained in `holdings_snapshot` (one row per account/date/instrument), never overwritten.
- Client/account identity is derived from the custodian file's own identifiers; `clients.email` starts null and is filled in manually by staff later.
- No AI agent, email-reply drafting, or client-facing email intake in this phase — those are separate, later phases.
- Deployment target is Azure (VM or Azure Function); this plan produces the CLI and pipeline code, not the Azure infrastructure itself.
- Every file load is one atomic DB transaction: all its rows commit or none do.
- Transient errors (Graph API 5xx/network, DB `OperationalError`) retry with backoff (max 3 attempts); validation errors never retry and always alert ops.

## Assumed custodian file schema

No real sample file exists yet. The parser assumes these columns; the mapping lives entirely in `parser.py` so it's a one-file change once a real sample arrives:

```
account_id, account_name, currency, instrument_id, instrument_name, quantity, price, market_value, as_of_date
```

Each row maps 1:1 to a `client` and an `account` with the same custodian identifier (no separate client-level ID exists in the assumed file). The schema already supports many-accounts-per-client for when a real client ID becomes available — only the loader's mapping would need to change, not the tables.

---

### Task 1: Project scaffolding & config

**Files:**
- Create: `pyproject.toml`
- Create: `.gitignore`
- Create: `.env.example`
- Create: `src/nextlvl/__init__.py`
- Create: `src/nextlvl/config.py`
- Test: `tests/test_config.py`

**Interfaces:**
- Produces: `Settings` (frozen dataclass) with fields `database_url, graph_tenant_id, graph_client_id, graph_client_secret, custodian_mailbox, ops_alert_email`, and `Settings.from_env() -> Settings` classmethod that raises `RuntimeError` if any required env var is missing.

- [ ] **Step 1: Create scaffolding files**

`pyproject.toml`:
```toml
[build-system]
requires = ["setuptools>=68"]
build-backend = "setuptools.build_meta"

[project]
name = "nextlvl"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
  "sqlalchemy>=2.0,<3.0",
  "alembic>=1.13,<2.0",
  "psycopg[binary]>=3.1,<4.0",
  "pandas>=2.2,<3.0",
  "openpyxl>=3.1,<4.0",
  "msal>=1.28,<2.0",
  "httpx>=0.27,<1.0",
  "tenacity>=8.2,<9.0",
  "python-dotenv>=1.0,<2.0",
]

[project.optional-dependencies]
dev = [
  "pytest>=8.0,<9.0",
  "pytest-cov>=5.0,<6.0",
  "testcontainers[postgres]>=4.7,<5.0",
]

[tool.setuptools.packages.find]
where = ["src"]
```

`.gitignore`:
```
__pycache__/
*.pyc
.venv/
.env
*.egg-info/
.pytest_cache/
```

`.env.example`:
```
DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/nextlvl
GRAPH_TENANT_ID=
GRAPH_CLIENT_ID=
GRAPH_CLIENT_SECRET=
CUSTODIAN_MAILBOX=custodian-feed@yourcompany.com
OPS_ALERT_EMAIL=ops@yourcompany.com
```

`src/nextlvl/__init__.py`: (empty file)

- [ ] **Step 2: Write the failing test**

`tests/test_config.py`:
```python
import pytest

from nextlvl.config import Settings


REQUIRED_VARS = {
    "DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db",
    "GRAPH_TENANT_ID": "tenant-123",
    "GRAPH_CLIENT_ID": "client-123",
    "GRAPH_CLIENT_SECRET": "secret-123",
    "CUSTODIAN_MAILBOX": "custodian@company.com",
    "OPS_ALERT_EMAIL": "ops@company.com",
}


def test_from_env_builds_settings(monkeypatch):
    for key, value in REQUIRED_VARS.items():
        monkeypatch.setenv(key, value)

    settings = Settings.from_env()

    assert settings.database_url == REQUIRED_VARS["DATABASE_URL"]
    assert settings.graph_tenant_id == REQUIRED_VARS["GRAPH_TENANT_ID"]
    assert settings.custodian_mailbox == REQUIRED_VARS["CUSTODIAN_MAILBOX"]
    assert settings.ops_alert_email == REQUIRED_VARS["OPS_ALERT_EMAIL"]


def test_from_env_raises_on_missing_var(monkeypatch):
    for key, value in REQUIRED_VARS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GRAPH_CLIENT_SECRET")

    with pytest.raises(RuntimeError, match="GRAPH_CLIENT_SECRET"):
        Settings.from_env()
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pip install -e ".[dev]" && pytest tests/test_config.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.config'`

- [ ] **Step 4: Write minimal implementation**

`src/nextlvl/config.py`:
```python
from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    database_url: str
    graph_tenant_id: str
    graph_client_id: str
    graph_client_secret: str
    custodian_mailbox: str
    ops_alert_email: str

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=_require_env("DATABASE_URL"),
            graph_tenant_id=_require_env("GRAPH_TENANT_ID"),
            graph_client_id=_require_env("GRAPH_CLIENT_ID"),
            graph_client_secret=_require_env("GRAPH_CLIENT_SECRET"),
            custodian_mailbox=_require_env("CUSTODIAN_MAILBOX"),
            ops_alert_email=_require_env("OPS_ALERT_EMAIL"),
        )


def _require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value
```

- [ ] **Step 5: Run test to verify it passes**

Run: `pytest tests/test_config.py -v`
Expected: PASS (2 passed)

- [ ] **Step 6: Commit**

```bash
git add pyproject.toml .gitignore .env.example src/nextlvl/__init__.py src/nextlvl/config.py tests/test_config.py
git commit -m "feat: add project scaffolding and env-based config"
```

---

### Task 2: Database schema

**Files:**
- Create: `src/nextlvl/db/__init__.py`
- Create: `src/nextlvl/db/models.py`
- Create: `src/nextlvl/db/session.py`
- Create: `alembic.ini`
- Create: `alembic/env.py`
- Create: `alembic/versions/0001_initial_schema.py`
- Create: `tests/conftest.py`
- Test: `tests/test_schema.py`

**Interfaces:**
- Consumes: `Settings` (Task 1) in `alembic/env.py`.
- Produces: `Base` (declarative base), `Client`, `Account`, `HoldingsSnapshot`, `IngestionRun` ORM models (`src/nextlvl/db/models.py`); `make_session_factory(database_url: str) -> sessionmaker` (`src/nextlvl/db/session.py`); pytest fixtures `postgres_container`, `engine`, `db_session` (`tests/conftest.py`) used by every later test file that touches the database.

- [ ] **Step 1: Write the failing test**

`tests/conftest.py`:
```python
from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from testcontainers.postgres import PostgresContainer

from nextlvl.db.models import Base


@pytest.fixture(scope="session")
def postgres_container():
    with PostgresContainer("postgres:16-alpine") as container:
        yield container


@pytest.fixture(scope="session")
def engine(postgres_container):
    url = postgres_container.get_connection_url()
    eng = create_engine(url, future=True)
    Base.metadata.create_all(eng)
    return eng


@pytest.fixture()
def db_session(engine):
    session_local = sessionmaker(bind=engine, future=True, expire_on_commit=False)
    session = session_local()
    yield session
    session.close()
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(text(f'TRUNCATE TABLE "{table.name}" RESTART IDENTITY CASCADE'))
```

`tests/test_schema.py`:
```python
from datetime import date

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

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


def test_alembic_migration_creates_expected_tables(postgres_container):
    url = postgres_container.get_connection_url()
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")

    eng = create_engine(url)
    inspector = inspect(eng)
    assert {"clients", "accounts", "holdings_snapshot", "ingestion_runs"} <= set(inspector.get_table_names())
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_schema.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.db'` (requires Docker running locally for the testcontainers Postgres to start)

- [ ] **Step 3: Write minimal implementation**

`src/nextlvl/db/__init__.py`: (empty file)

`src/nextlvl/db/models.py`:
```python
from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Client(Base):
    __tablename__ = "clients"

    client_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    custodian_client_id: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    display_name: Mapped[str] = mapped_column(String, nullable=False)
    email: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    accounts: Mapped[list["Account"]] = relationship(back_populates="client")


class Account(Base):
    __tablename__ = "accounts"

    account_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.client_id"), nullable=False)
    custodian_account_id: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    account_name: Mapped[str | None] = mapped_column(String, nullable=True)
    currency: Mapped[str | None] = mapped_column(String, nullable=True)

    client: Mapped["Client"] = relationship(back_populates="accounts")


class HoldingsSnapshot(Base):
    __tablename__ = "holdings_snapshot"
    __table_args__ = (
        UniqueConstraint(
            "account_id", "as_of_date", "instrument_id", name="uq_holdings_account_date_instrument"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("accounts.account_id"), nullable=False)
    as_of_date: Mapped[dt.date] = mapped_column(Date, nullable=False)
    instrument_id: Mapped[str] = mapped_column(String, nullable=False)
    instrument_name: Mapped[str | None] = mapped_column(String, nullable=True)
    quantity: Mapped[float] = mapped_column(Numeric(asdecimal=False), nullable=False)
    price: Mapped[float] = mapped_column(Numeric(asdecimal=False), nullable=False)
    market_value: Mapped[float] = mapped_column(Numeric(asdecimal=False), nullable=False)
    currency: Mapped[str | None] = mapped_column(String, nullable=True)
    ingested_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class IngestionRun(Base):
    __tablename__ = "ingestion_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    source_message_id: Mapped[str | None] = mapped_column(String, nullable=True)
    file_name: Mapped[str | None] = mapped_column(String, nullable=True)
    file_hash: Mapped[str | None] = mapped_column(String, unique=True, nullable=True)
    status: Mapped[str] = mapped_column(String, nullable=False)
    rows_loaded: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[str | None] = mapped_column(String, nullable=True)
```

`src/nextlvl/db/session.py`:
```python
from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker


def make_session_factory(database_url: str) -> sessionmaker[Session]:
    engine = create_engine(database_url, future=True)
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)
```

`alembic.ini`:
```ini
[alembic]
script_location = alembic

[loggers]
keys = root,sqlalchemy,alembic

[handlers]
keys = console

[formatters]
keys = generic

[logger_root]
level = WARN
handlers = console

[logger_sqlalchemy]
level = WARN
handlers =
qualname = sqlalchemy.engine

[logger_alembic]
level = INFO
handlers =
qualname = alembic

[handler_console]
class = StreamHandler
args = (sys.stderr,)
level = NOTSET
formatter = generic

[formatter_generic]
format = %(levelname)-5.5s [%(name)s] %(message)s
```

`alembic/env.py`:
```python
from __future__ import annotations

from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from nextlvl.config import Settings
from nextlvl.db.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    return Settings.from_env().database_url


def run_migrations_offline() -> None:
    context.configure(url=get_url(), target_metadata=target_metadata, literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    configuration = config.get_section(config.config_ini_section) or {}
    configuration["sqlalchemy.url"] = get_url()
    connectable = engine_from_config(configuration, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
```

`alembic/versions/0001_initial_schema.py`:
```python
"""initial schema

Revision ID: 0001
Revises:
Create Date: 2026-07-07
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "clients",
        sa.Column("client_id", sa.Integer(), primary_key=True),
        sa.Column("custodian_client_id", sa.String(), nullable=False, unique=True),
        sa.Column("display_name", sa.String(), nullable=False),
        sa.Column("email", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )

    op.create_table(
        "accounts",
        sa.Column("account_id", sa.Integer(), primary_key=True),
        sa.Column("client_id", sa.Integer(), sa.ForeignKey("clients.client_id"), nullable=False),
        sa.Column("custodian_account_id", sa.String(), nullable=False, unique=True),
        sa.Column("account_name", sa.String(), nullable=True),
        sa.Column("currency", sa.String(), nullable=True),
    )

    op.create_table(
        "holdings_snapshot",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("accounts.account_id"), nullable=False),
        sa.Column("as_of_date", sa.Date(), nullable=False),
        sa.Column("instrument_id", sa.String(), nullable=False),
        sa.Column("instrument_name", sa.String(), nullable=True),
        sa.Column("quantity", sa.Numeric(), nullable=False),
        sa.Column("price", sa.Numeric(), nullable=False),
        sa.Column("market_value", sa.Numeric(), nullable=False),
        sa.Column("currency", sa.String(), nullable=True),
        sa.Column("ingested_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint(
            "account_id", "as_of_date", "instrument_id", name="uq_holdings_account_date_instrument"
        ),
    )

    op.create_table(
        "ingestion_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("run_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("source_message_id", sa.String(), nullable=True),
        sa.Column("file_name", sa.String(), nullable=True),
        sa.Column("file_hash", sa.String(), nullable=True, unique=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("rows_loaded", sa.Integer(), nullable=True),
        sa.Column("error_message", sa.String(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("ingestion_runs")
    op.drop_table("holdings_snapshot")
    op.drop_table("accounts")
    op.drop_table("clients")
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_schema.py -v`
Expected: PASS (3 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/db alembic.ini alembic tests/conftest.py tests/test_schema.py
git commit -m "feat: add PostgreSQL schema (models + Alembic migration)"
```

---

### Task 3: Custodian file parser

**Files:**
- Create: `src/nextlvl/parser.py`
- Create: `tests/fixtures/sample_holdings.csv`
- Create: `tests/fixtures/malformed_missing_column.csv`
- Create: `tests/fixtures/malformed_bad_quantity.csv`
- Create: `tests/fixtures/malformed_empty.csv`
- Test: `tests/test_parser.py`

**Interfaces:**
- Produces: `HoldingRow` (frozen dataclass: `account_id, account_name, currency, instrument_id, instrument_name, quantity, price, market_value, as_of_date`), `ParserValidationError(Exception)`, `parse_holdings_file(path: Path) -> list[HoldingRow]`.

- [ ] **Step 1: Create fixture files**

`tests/fixtures/sample_holdings.csv`:
```
account_id,account_name,currency,instrument_id,instrument_name,quantity,price,market_value,as_of_date
ACC001,Jane Doe,USD,US0378331005,Apple Inc,100,190.50,19050.00,2026-07-06
ACC002,John Smith,USD,US5949181045,Microsoft Corp,50,410.00,20500.00,2026-07-06
```

`tests/fixtures/malformed_missing_column.csv`:
```
account_id,account_name,instrument_id,instrument_name,quantity,price,market_value,as_of_date
ACC001,Jane Doe,US0378331005,Apple Inc,100,190.50,19050.00,2026-07-06
```

`tests/fixtures/malformed_bad_quantity.csv`:
```
account_id,account_name,currency,instrument_id,instrument_name,quantity,price,market_value,as_of_date
ACC001,Jane Doe,USD,US0378331005,Apple Inc,not_a_number,190.50,19050.00,2026-07-06
```

`tests/fixtures/malformed_empty.csv`:
```
account_id,account_name,currency,instrument_id,instrument_name,quantity,price,market_value,as_of_date
```

- [ ] **Step 2: Write the failing test**

`tests/test_parser.py`:
```python
from datetime import date
from pathlib import Path

import pytest

from nextlvl.parser import HoldingRow, ParserValidationError, parse_holdings_file

FIXTURES = Path(__file__).parent / "fixtures"


def test_parse_valid_csv_returns_holding_rows():
    rows = parse_holdings_file(FIXTURES / "sample_holdings.csv")
    assert len(rows) == 2
    assert rows[0] == HoldingRow(
        account_id="ACC001",
        account_name="Jane Doe",
        currency="USD",
        instrument_id="US0378331005",
        instrument_name="Apple Inc",
        quantity=100.0,
        price=190.5,
        market_value=19050.0,
        as_of_date=date(2026, 7, 6),
    )


def test_parse_missing_column_raises():
    with pytest.raises(ParserValidationError, match="Missing required columns"):
        parse_holdings_file(FIXTURES / "malformed_missing_column.csv")


def test_parse_non_numeric_quantity_raises():
    with pytest.raises(ParserValidationError, match="non-numeric"):
        parse_holdings_file(FIXTURES / "malformed_bad_quantity.csv")


def test_parse_empty_file_raises():
    with pytest.raises(ParserValidationError, match="no data rows"):
        parse_holdings_file(FIXTURES / "malformed_empty.csv")


def test_parse_unsupported_extension_raises(tmp_path):
    bad_file = tmp_path / "data.txt"
    bad_file.write_text("account_id\n1")
    with pytest.raises(ParserValidationError, match="Unsupported file extension"):
        parse_holdings_file(bad_file)
```

- [ ] **Step 3: Run test to verify it fails**

Run: `pytest tests/test_parser.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.parser'`

- [ ] **Step 4: Write minimal implementation**

`src/nextlvl/parser.py`:
```python
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pandas as pd

REQUIRED_COLUMNS = [
    "account_id",
    "account_name",
    "currency",
    "instrument_id",
    "instrument_name",
    "quantity",
    "price",
    "market_value",
    "as_of_date",
]


class ParserValidationError(Exception):
    pass


@dataclass(frozen=True)
class HoldingRow:
    account_id: str
    account_name: str
    currency: str
    instrument_id: str
    instrument_name: str
    quantity: float
    price: float
    market_value: float
    as_of_date: date


def parse_holdings_file(path: Path) -> list[HoldingRow]:
    if path.suffix.lower() == ".csv":
        df = pd.read_csv(path)
    elif path.suffix.lower() in (".xlsx", ".xls"):
        df = pd.read_excel(path)
    else:
        raise ParserValidationError(f"Unsupported file extension: {path.suffix}")

    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        raise ParserValidationError(f"Missing required columns: {missing}")

    if df.empty:
        raise ParserValidationError("File contains no data rows")

    for col in ("quantity", "price", "market_value"):
        if not pd.api.types.is_numeric_dtype(df[col]):
            try:
                df[col] = pd.to_numeric(df[col])
            except (ValueError, TypeError) as exc:
                raise ParserValidationError(f"Column '{col}' contains non-numeric values") from exc

    try:
        as_of_dates = pd.to_datetime(df["as_of_date"]).dt.date
    except (ValueError, TypeError) as exc:
        raise ParserValidationError("Column 'as_of_date' contains unparseable dates") from exc

    rows: list[HoldingRow] = []
    for i, record in enumerate(df.to_dict(orient="records")):
        rows.append(
            HoldingRow(
                account_id=str(record["account_id"]),
                account_name=str(record["account_name"]),
                currency=str(record["currency"]),
                instrument_id=str(record["instrument_id"]),
                instrument_name=str(record["instrument_name"]),
                quantity=float(record["quantity"]),
                price=float(record["price"]),
                market_value=float(record["market_value"]),
                as_of_date=as_of_dates.iloc[i],
            )
        )
    return rows
```

- [ ] **Step 5: Run test to verify it passes**

Run: `pytest tests/test_parser.py -v`
Expected: PASS (5 passed)

- [ ] **Step 6: Commit**

```bash
git add src/nextlvl/parser.py tests/fixtures tests/test_parser.py
git commit -m "feat: add custodian CSV/Excel holdings parser"
```

---

### Task 4: Database loader

**Files:**
- Create: `src/nextlvl/loader.py`
- Test: `tests/test_loader.py`

**Interfaces:**
- Consumes: `HoldingRow` (Task 3); `Client, Account, HoldingsSnapshot, IngestionRun` and `db_session` fixture (Task 2).
- Produces: `compute_file_hash(path: Path) -> str`, `already_ingested(session, file_hash: str) -> bool`, `load_holdings(session, rows: list[HoldingRow], *, file_name: str, file_hash: str, source_message_id: str | None, max_attempts: int = 3) -> int`, `record_failed_run(session, *, file_name, file_hash, source_message_id, error_message) -> None`, `get_last_successful_run_time(session) -> datetime | None`.

- [ ] **Step 1: Write the failing test**

`tests/test_loader.py`:
```python
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from nextlvl.db.models import Account, Client, HoldingsSnapshot, IngestionRun
from nextlvl.loader import (
    already_ingested,
    compute_file_hash,
    get_last_successful_run_time,
    load_holdings,
    record_failed_run,
)
from nextlvl.parser import HoldingRow


def make_row(**overrides) -> HoldingRow:
    defaults = dict(
        account_id="ACC001",
        account_name="Jane Doe",
        currency="USD",
        instrument_id="US0378331005",
        instrument_name="Apple Inc",
        quantity=100.0,
        price=190.5,
        market_value=19050.0,
        as_of_date=date(2026, 7, 6),
    )
    defaults.update(overrides)
    return HoldingRow(**defaults)


class _FlakyCommitSession:
    """Delegates everything to a real session but fails the first N commits."""

    def __init__(self, real_session, fail_times: int):
        self._real = real_session
        self._fail_times = fail_times
        self._commit_calls = 0

    def __getattr__(self, name):
        return getattr(self._real, name)

    def commit(self):
        self._commit_calls += 1
        if self._commit_calls <= self._fail_times:
            raise OperationalError("commit", {}, Exception("connection dropped"))
        self._real.commit()


def test_load_holdings_creates_client_account_and_snapshot(db_session):
    rows = [make_row()]
    count = load_holdings(db_session, rows, file_name="f.csv", file_hash="hash1", source_message_id="msg1")

    assert count == 1
    client = db_session.execute(select(Client)).scalar_one()
    assert client.custodian_client_id == "ACC001"
    account = db_session.execute(select(Account)).scalar_one()
    assert account.custodian_account_id == "ACC001"
    snapshot = db_session.execute(select(HoldingsSnapshot)).scalar_one()
    assert snapshot.market_value == 19050.0
    run = db_session.execute(select(IngestionRun)).scalar_one()
    assert run.status == "success"
    assert run.rows_loaded == 1


def test_already_ingested_detects_prior_success(db_session):
    rows = [make_row()]
    assert already_ingested(db_session, "hash1") is False
    load_holdings(db_session, rows, file_name="f.csv", file_hash="hash1", source_message_id="msg1")
    assert already_ingested(db_session, "hash1") is True


def test_record_failed_run_logs_error(db_session):
    record_failed_run(
        db_session,
        file_name="bad.csv",
        file_hash="hash2",
        source_message_id="msg2",
        error_message="Missing required columns: ['currency']",
    )
    run = db_session.execute(select(IngestionRun)).scalar_one()
    assert run.status == "failed"
    assert "Missing required columns" in run.error_message


def test_compute_file_hash_is_deterministic(tmp_path):
    f = tmp_path / "a.csv"
    f.write_text("hello")
    assert compute_file_hash(f) == compute_file_hash(f)


def test_get_last_successful_run_time_returns_none_when_empty(db_session):
    assert get_last_successful_run_time(db_session) is None


def test_get_last_successful_run_time_returns_latest(db_session):
    load_holdings(db_session, [make_row()], file_name="f.csv", file_hash="hash1", source_message_id="msg1")
    result = get_last_successful_run_time(db_session)
    assert result is not None


def test_load_holdings_retries_on_operational_error(db_session):
    flaky = _FlakyCommitSession(db_session, fail_times=1)
    rows = [make_row()]

    count = load_holdings(flaky, rows, file_name="f.csv", file_hash="hash1", source_message_id="msg1")

    assert count == 1
    snapshot = db_session.execute(select(HoldingsSnapshot)).scalar_one()
    assert snapshot.instrument_id == "US0378331005"


def test_load_holdings_raises_after_max_attempts(db_session):
    flaky = _FlakyCommitSession(db_session, fail_times=5)
    rows = [make_row()]

    with pytest.raises(OperationalError):
        load_holdings(
            flaky, rows, file_name="f.csv", file_hash="hash1", source_message_id="msg1", max_attempts=3
        )
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_loader.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.loader'`

- [ ] **Step 3: Write minimal implementation**

`src/nextlvl/loader.py`:
```python
from __future__ import annotations

import hashlib
import time
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from nextlvl.db.models import Account, Client, HoldingsSnapshot, IngestionRun
from nextlvl.parser import HoldingRow


def compute_file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(8192), b""):
            digest.update(chunk)
    return digest.hexdigest()


def already_ingested(session: Session, file_hash: str) -> bool:
    stmt = select(IngestionRun).where(
        IngestionRun.file_hash == file_hash, IngestionRun.status == "success"
    )
    return session.execute(stmt).scalar_one_or_none() is not None


def get_last_successful_run_time(session: Session) -> datetime | None:
    stmt = (
        select(IngestionRun.run_at)
        .where(IngestionRun.status == "success")
        .order_by(IngestionRun.run_at.desc())
        .limit(1)
    )
    return session.execute(stmt).scalar_one_or_none()


def _do_load(
    session: Session,
    rows: list[HoldingRow],
    *,
    file_name: str,
    file_hash: str,
    source_message_id: str | None,
) -> None:
    for row in rows:
        client_id = session.execute(
            pg_insert(Client)
            .values(custodian_client_id=row.account_id, display_name=row.account_name)
            .on_conflict_do_update(
                index_elements=[Client.custodian_client_id],
                set_={"display_name": row.account_name},
            )
            .returning(Client.client_id)
        ).scalar_one()

        account_id = session.execute(
            pg_insert(Account)
            .values(
                client_id=client_id,
                custodian_account_id=row.account_id,
                account_name=row.account_name,
                currency=row.currency,
            )
            .on_conflict_do_update(
                index_elements=[Account.custodian_account_id],
                set_={"account_name": row.account_name, "currency": row.currency},
            )
            .returning(Account.account_id)
        ).scalar_one()

        session.execute(
            pg_insert(HoldingsSnapshot)
            .values(
                account_id=account_id,
                as_of_date=row.as_of_date,
                instrument_id=row.instrument_id,
                instrument_name=row.instrument_name,
                quantity=row.quantity,
                price=row.price,
                market_value=row.market_value,
                currency=row.currency,
            )
            .on_conflict_do_update(
                constraint="uq_holdings_account_date_instrument",
                set_={
                    "instrument_name": row.instrument_name,
                    "quantity": row.quantity,
                    "price": row.price,
                    "market_value": row.market_value,
                    "currency": row.currency,
                },
            )
        )

    session.add(
        IngestionRun(
            source_message_id=source_message_id,
            file_name=file_name,
            file_hash=file_hash,
            status="success",
            rows_loaded=len(rows),
        )
    )
    session.commit()


def load_holdings(
    session: Session,
    rows: list[HoldingRow],
    *,
    file_name: str,
    file_hash: str,
    source_message_id: str | None,
    max_attempts: int = 3,
) -> int:
    delay = 0.1
    for attempt in range(1, max_attempts + 1):
        try:
            _do_load(
                session, rows, file_name=file_name, file_hash=file_hash, source_message_id=source_message_id
            )
            return len(rows)
        except OperationalError:
            session.rollback()  # a failed commit leaves the session dirty; must roll back before retrying
            if attempt == max_attempts:
                raise
            time.sleep(delay)
            delay *= 2
    raise AssertionError("unreachable")


def record_failed_run(
    session: Session,
    *,
    file_name: str,
    file_hash: str | None,
    source_message_id: str | None,
    error_message: str,
) -> None:
    session.rollback()
    session.add(
        IngestionRun(
            source_message_id=source_message_id,
            file_name=file_name,
            file_hash=file_hash,
            status="failed",
            error_message=error_message,
        )
    )
    session.commit()
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_loader.py -v`
Expected: PASS (8 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/loader.py tests/test_loader.py
git commit -m "feat: add idempotent holdings loader with retry-on-transient-error"
```

---

### Task 5: Microsoft Graph API client

**Files:**
- Create: `src/nextlvl/graph_client.py`
- Test: `tests/test_graph_client.py`

**Interfaces:**
- Produces: `EmailAttachment` (frozen dataclass: `message_id, file_name, content: bytes`), `GraphAuthError(Exception)`, `GraphClient(tenant_id, client_id, client_secret, mailbox, *, http_client=None)` with methods `.list_new_attachments(since: datetime) -> list[EmailAttachment]` and `.send_mail(*, to: str, subject: str, body: str) -> None`.

- [ ] **Step 1: Write the failing test**

`tests/test_graph_client.py`:
```python
import base64
import json
from datetime import datetime, timezone

import httpx
import pytest

from nextlvl.graph_client import EmailAttachment, GraphAuthError, GraphClient


@pytest.fixture()
def mock_token(monkeypatch):
    monkeypatch.setattr(
        "msal.ConfidentialClientApplication.acquire_token_for_client",
        lambda self, scopes: {"access_token": "fake-token"},
    )


def _client_with_transport(transport: httpx.MockTransport) -> GraphClient:
    http_client = httpx.Client(base_url="https://graph.microsoft.com/v1.0", transport=transport)
    return GraphClient(
        tenant_id="tenant",
        client_id="client",
        client_secret="secret",
        mailbox="custodian@company.com",
        http_client=http_client,
    )


def test_list_new_attachments_returns_file_attachments(mock_token):
    encoded = base64.b64encode(b"csv,data").decode()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            return httpx.Response(
                200,
                json={"value": [{"id": "msg1", "receivedDateTime": "2026-07-06T10:00:00Z", "hasAttachments": True}]},
            )
        if request.url.path.endswith("/attachments"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "name": "holdings.csv",
                            "contentBytes": encoded,
                        }
                    ]
                },
            )
        return httpx.Response(404)

    client = _client_with_transport(httpx.MockTransport(handler))
    attachments = client.list_new_attachments(since=datetime(2026, 7, 6, tzinfo=timezone.utc))

    assert attachments == [EmailAttachment(message_id="msg1", file_name="holdings.csv", content=b"csv,data")]


def test_list_new_attachments_ignores_non_file_attachments(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            return httpx.Response(
                200,
                json={"value": [{"id": "msg1", "receivedDateTime": "2026-07-06T10:00:00Z", "hasAttachments": True}]},
            )
        if request.url.path.endswith("/attachments"):
            return httpx.Response(
                200,
                json={"value": [{"@odata.type": "#microsoft.graph.itemAttachment", "name": "invite.ics"}]},
            )
        return httpx.Response(404)

    client = _client_with_transport(httpx.MockTransport(handler))
    attachments = client.list_new_attachments(since=datetime(2026, 7, 6, tzinfo=timezone.utc))
    assert attachments == []


def test_get_token_raises_graph_auth_error_on_failure(monkeypatch):
    monkeypatch.setattr(
        "msal.ConfidentialClientApplication.acquire_token_for_client",
        lambda self, scopes: {"error": "invalid_client", "error_description": "bad secret"},
    )
    client = _client_with_transport(httpx.MockTransport(lambda r: httpx.Response(200, json={"value": []})))
    with pytest.raises(GraphAuthError, match="bad secret"):
        client.list_new_attachments(since=datetime(2026, 7, 6, tzinfo=timezone.utc))


def test_list_new_attachments_retries_on_transient_5xx(mock_token):
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            call_count["n"] += 1
            if call_count["n"] < 2:
                return httpx.Response(503)
            return httpx.Response(200, json={"value": []})
        return httpx.Response(404)

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.list_new_attachments(since=datetime(2026, 7, 6, tzinfo=timezone.utc))

    assert result == []
    assert call_count["n"] == 2


def test_list_new_attachments_raises_after_exhausting_retries(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    client = _client_with_transport(httpx.MockTransport(handler))
    with pytest.raises(httpx.HTTPStatusError):
        client.list_new_attachments(since=datetime(2026, 7, 6, tzinfo=timezone.utc))


def test_send_mail_posts_expected_payload(mock_token):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(202)

    client = _client_with_transport(httpx.MockTransport(handler))
    client.send_mail(to="ops@company.com", subject="Ingestion failed", body="details")

    assert captured["path"].endswith("/sendMail")
    assert captured["body"]["message"]["subject"] == "Ingestion failed"
    assert captured["body"]["message"]["toRecipients"][0]["emailAddress"]["address"] == "ops@company.com"
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_graph_client.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.graph_client'`

- [ ] **Step 3: Write minimal implementation**

`src/nextlvl/graph_client.py`:
```python
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime

import httpx
import msal
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = ["https://graph.microsoft.com/.default"]


@dataclass(frozen=True)
class EmailAttachment:
    message_id: str
    file_name: str
    content: bytes


class GraphAuthError(Exception):
    pass


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


graph_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.1, min=0.1, max=1),
    reraise=True,
)


class GraphClient:
    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        mailbox: str,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._mailbox = mailbox
        self._http = http_client or httpx.Client(base_url=GRAPH_BASE_URL, timeout=30.0)
        self._msal_app = msal.ConfidentialClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            client_credential=client_secret,
        )

    def _get_token(self) -> str:
        result = self._msal_app.acquire_token_for_client(scopes=GRAPH_SCOPE)
        if "access_token" not in result:
            raise GraphAuthError(
                f"Failed to acquire Graph token: {result.get('error_description', result)}"
            )
        return result["access_token"]

    @graph_retry
    def _request(self, method: str, path: str, headers: dict, **kwargs) -> httpx.Response:
        response = self._http.request(method, path, headers=headers, **kwargs)
        response.raise_for_status()
        return response

    def list_new_attachments(self, since: datetime) -> list[EmailAttachment]:
        token = self._get_token()
        headers = {"Authorization": f"Bearer {token}"}
        since_iso = since.strftime("%Y-%m-%dT%H:%M:%SZ")

        response = self._request(
            "GET",
            f"/users/{self._mailbox}/messages",
            headers,
            params={
                "$filter": f"receivedDateTime ge {since_iso} and hasAttachments eq true",
                "$select": "id,receivedDateTime,hasAttachments",
                "$orderby": "receivedDateTime asc",
            },
        )
        messages = response.json().get("value", [])

        attachments: list[EmailAttachment] = []
        for message in messages:
            message_id = message["id"]
            att_response = self._request(
                "GET", f"/users/{self._mailbox}/messages/{message_id}/attachments", headers
            )
            for attachment in att_response.json().get("value", []):
                if attachment.get("@odata.type") != "#microsoft.graph.fileAttachment":
                    continue
                content = base64.b64decode(attachment["contentBytes"])
                attachments.append(
                    EmailAttachment(message_id=message_id, file_name=attachment["name"], content=content)
                )
        return attachments

    def send_mail(self, *, to: str, subject: str, body: str) -> None:
        token = self._get_token()
        headers = {"Authorization": f"Bearer {token}"}
        payload = {
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": body},
                "toRecipients": [{"emailAddress": {"address": to}}],
            }
        }
        self._request("POST", f"/users/{self._mailbox}/sendMail", headers, json=payload)
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_graph_client.py -v`
Expected: PASS (6 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/graph_client.py tests/test_graph_client.py
git commit -m "feat: add Microsoft Graph API client with retry-on-5xx"
```

---

### Task 6: Pipeline orchestration

**Files:**
- Create: `src/nextlvl/pipeline.py`
- Test: `tests/test_pipeline_integration.py`

**Interfaces:**
- Consumes: `GraphClient`, `EmailAttachment` (Task 5); `parse_holdings_file`, `ParserValidationError` (Task 3); `already_ingested`, `compute_file_hash`, `load_holdings`, `record_failed_run` (Task 4).
- Produces: `run_pipeline(session, graph_client, *, since: datetime, ops_alert_email: str, dry_run: bool = False) -> list[str]` (returns processed file names).

- [ ] **Step 1: Write the failing test**

`tests/test_pipeline_integration.py`:
```python
import base64
import json
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import select

from nextlvl.db.models import HoldingsSnapshot, IngestionRun
from nextlvl.graph_client import GraphClient
from nextlvl.pipeline import run_pipeline

VALID_CSV = (
    "account_id,account_name,currency,instrument_id,instrument_name,quantity,price,market_value,as_of_date\n"
    "ACC001,Jane Doe,USD,US0378331005,Apple Inc,100,190.50,19050.00,2026-07-06\n"
)

MALFORMED_CSV = (
    "account_id,account_name,instrument_id,instrument_name,quantity,price,market_value,as_of_date\n"
    "ACC001,Jane Doe,US0378331005,Apple Inc,100,190.50,19050.00,2026-07-06\n"
)


def make_graph_client(file_name: str, content: str, sent_mail: list) -> GraphClient:
    encoded = base64.b64encode(content.encode()).decode()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            return httpx.Response(
                200,
                json={"value": [{"id": "msg1", "receivedDateTime": "2026-07-06T10:00:00Z", "hasAttachments": True}]},
            )
        if request.url.path.endswith("/attachments"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "@odata.type": "#microsoft.graph.fileAttachment",
                            "name": file_name,
                            "contentBytes": encoded,
                        }
                    ]
                },
            )
        if request.url.path.endswith("/sendMail"):
            sent_mail.append(json.loads(request.content))
            return httpx.Response(202)
        return httpx.Response(404)

    http_client = httpx.Client(base_url="https://graph.microsoft.com/v1.0", transport=httpx.MockTransport(handler))
    return GraphClient(
        tenant_id="t", client_id="c", client_secret="s", mailbox="custodian@company.com", http_client=http_client
    )


@pytest.fixture(autouse=True)
def mock_token(monkeypatch):
    monkeypatch.setattr(
        "msal.ConfidentialClientApplication.acquire_token_for_client",
        lambda self, scopes: {"access_token": "fake-token"},
    )


def test_pipeline_loads_valid_file(db_session):
    sent_mail: list = []
    client = make_graph_client("holdings.csv", VALID_CSV, sent_mail)

    processed = run_pipeline(
        db_session, client, since=datetime(2026, 7, 5, tzinfo=timezone.utc), ops_alert_email="ops@company.com"
    )

    assert processed == ["holdings.csv"]
    snapshots = db_session.execute(select(HoldingsSnapshot)).scalars().all()
    assert len(snapshots) == 1
    assert sent_mail == []


def test_pipeline_skips_already_ingested_file(db_session):
    sent_mail: list = []
    client = make_graph_client("holdings.csv", VALID_CSV, sent_mail)

    run_pipeline(db_session, client, since=datetime(2026, 7, 5, tzinfo=timezone.utc), ops_alert_email="ops@company.com")
    processed_second = run_pipeline(
        db_session, client, since=datetime(2026, 7, 5, tzinfo=timezone.utc), ops_alert_email="ops@company.com"
    )

    assert processed_second == []
    snapshots = db_session.execute(select(HoldingsSnapshot)).scalars().all()
    assert len(snapshots) == 1


def test_pipeline_logs_and_alerts_on_malformed_file(db_session):
    sent_mail: list = []
    client = make_graph_client("bad.csv", MALFORMED_CSV, sent_mail)

    processed = run_pipeline(
        db_session, client, since=datetime(2026, 7, 5, tzinfo=timezone.utc), ops_alert_email="ops@company.com"
    )

    assert processed == []
    run = db_session.execute(select(IngestionRun)).scalar_one()
    assert run.status == "failed"
    assert "Missing required columns" in run.error_message
    assert len(sent_mail) == 1
    assert sent_mail[0]["message"]["toRecipients"][0]["emailAddress"]["address"] == "ops@company.com"


def test_pipeline_dry_run_does_not_write(db_session):
    sent_mail: list = []
    client = make_graph_client("holdings.csv", VALID_CSV, sent_mail)

    processed = run_pipeline(
        db_session,
        client,
        since=datetime(2026, 7, 5, tzinfo=timezone.utc),
        ops_alert_email="ops@company.com",
        dry_run=True,
    )

    assert processed == ["holdings.csv"]
    snapshots = db_session.execute(select(HoldingsSnapshot)).scalars().all()
    assert snapshots == []
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_pipeline_integration.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.pipeline'`

- [ ] **Step 3: Write minimal implementation**

`src/nextlvl/pipeline.py`:
```python
from __future__ import annotations

import logging
import tempfile
from datetime import datetime
from pathlib import Path

from sqlalchemy.orm import Session

from nextlvl.graph_client import GraphClient
from nextlvl.loader import already_ingested, compute_file_hash, load_holdings, record_failed_run
from nextlvl.parser import ParserValidationError, parse_holdings_file

logger = logging.getLogger(__name__)


def run_pipeline(
    session: Session,
    graph_client: GraphClient,
    *,
    since: datetime,
    ops_alert_email: str,
    dry_run: bool = False,
) -> list[str]:
    processed: list[str] = []
    attachments = graph_client.list_new_attachments(since=since)

    for attachment in attachments:
        with tempfile.NamedTemporaryFile(suffix=Path(attachment.file_name).suffix, delete=False) as tmp:
            tmp.write(attachment.content)
            tmp_path = Path(tmp.name)

        try:
            file_hash = compute_file_hash(tmp_path)

            if already_ingested(session, file_hash):
                logger.info("Skipping already-ingested file: %s", attachment.file_name)
                continue

            rows = parse_holdings_file(tmp_path)

            if dry_run:
                logger.info("Dry run: %s parsed %d rows, not written", attachment.file_name, len(rows))
                processed.append(attachment.file_name)
                continue

            load_holdings(
                session,
                rows,
                file_name=attachment.file_name,
                file_hash=file_hash,
                source_message_id=attachment.message_id,
            )
            processed.append(attachment.file_name)

        except ParserValidationError as exc:
            record_failed_run(
                session,
                file_name=attachment.file_name,
                file_hash=None,
                source_message_id=attachment.message_id,
                error_message=str(exc),
            )
            graph_client.send_mail(
                to=ops_alert_email,
                subject=f"Ingestion failed: {attachment.file_name}",
                body=f"Failed to ingest {attachment.file_name} from message {attachment.message_id}:\n{exc}",
            )
        finally:
            tmp_path.unlink(missing_ok=True)

    return processed
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_pipeline_integration.py -v`
Expected: PASS (4 passed)

- [ ] **Step 5: Commit**

```bash
git add src/nextlvl/pipeline.py tests/test_pipeline_integration.py
git commit -m "feat: add pipeline orchestration with idempotent skip and ops alerting"
```

---

### Task 7: CLI entrypoint & deployment docs

**Files:**
- Create: `src/nextlvl/cli.py`
- Test: `tests/test_cli.py`
- Modify: `pyproject.toml` (add `[project.scripts]`)
- Create: `README.md`

**Interfaces:**
- Consumes: `Settings` (Task 1), `make_session_factory` (Task 2), `GraphClient` (Task 5), `get_last_successful_run_time` (Task 4), `run_pipeline` (Task 6).
- Produces: `main() -> None`, console script `nextlvl-ingest`.

- [ ] **Step 1: Write the failing test**

`tests/test_cli.py`:
```python
from datetime import datetime, timezone

import pytest

from nextlvl import cli
from nextlvl.config import Settings


@pytest.fixture()
def fake_settings():
    return Settings(
        database_url="postgresql://x",
        graph_tenant_id="t",
        graph_client_id="c",
        graph_client_secret="s",
        custodian_mailbox="mailbox@company.com",
        ops_alert_email="ops@company.com",
    )


class FakeSessionContext:
    def __enter__(self):
        return object()

    def __exit__(self, *exc):
        return False


def test_main_invokes_pipeline_with_dry_run_flag(monkeypatch, fake_settings):
    captured = {}

    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: fake_settings))
    monkeypatch.setattr(cli, "make_session_factory", lambda url: (lambda: FakeSessionContext()))
    monkeypatch.setattr(cli, "GraphClient", lambda **kwargs: object())
    monkeypatch.setattr(
        cli, "get_last_successful_run_time", lambda session: datetime(2026, 7, 6, tzinfo=timezone.utc)
    )

    def fake_run_pipeline(session, graph_client, *, since, ops_alert_email, dry_run):
        captured["dry_run"] = dry_run
        captured["ops_alert_email"] = ops_alert_email
        return []

    monkeypatch.setattr(cli, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr("sys.argv", ["nextlvl-ingest", "--dry-run"])

    cli.main()

    assert captured["dry_run"] is True
    assert captured["ops_alert_email"] == "ops@company.com"


def test_main_defaults_to_no_dry_run(monkeypatch, fake_settings):
    captured = {}

    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: fake_settings))
    monkeypatch.setattr(cli, "make_session_factory", lambda url: (lambda: FakeSessionContext()))
    monkeypatch.setattr(cli, "GraphClient", lambda **kwargs: object())
    monkeypatch.setattr(
        cli, "get_last_successful_run_time", lambda session: datetime(2026, 7, 6, tzinfo=timezone.utc)
    )

    def fake_run_pipeline(session, graph_client, *, since, ops_alert_email, dry_run):
        captured["dry_run"] = dry_run
        return []

    monkeypatch.setattr(cli, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr("sys.argv", ["nextlvl-ingest"])

    cli.main()

    assert captured["dry_run"] is False
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_cli.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'nextlvl.cli'`

- [ ] **Step 3: Write minimal implementation**

`src/nextlvl/cli.py`:
```python
from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta, timezone

from nextlvl.config import Settings
from nextlvl.db.session import make_session_factory
from nextlvl.graph_client import GraphClient
from nextlvl.loader import get_last_successful_run_time
from nextlvl.pipeline import run_pipeline

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the custodian holdings ingestion pipeline")
    parser.add_argument(
        "--dry-run", action="store_true", help="Parse and validate only, do not write to the database"
    )
    args = parser.parse_args()

    settings = Settings.from_env()
    session_factory = make_session_factory(settings.database_url)
    graph_client = GraphClient(
        tenant_id=settings.graph_tenant_id,
        client_id=settings.graph_client_id,
        client_secret=settings.graph_client_secret,
        mailbox=settings.custodian_mailbox,
    )

    with session_factory() as session:
        since = get_last_successful_run_time(session) or (datetime.now(timezone.utc) - timedelta(days=2))
        processed = run_pipeline(
            session,
            graph_client,
            since=since,
            ops_alert_email=settings.ops_alert_email,
            dry_run=args.dry_run,
        )
        logger.info("Processed %d file(s): %s", len(processed), processed)


if __name__ == "__main__":
    main()
```

Add to `pyproject.toml` under `[project]`:
```toml
[project.scripts]
nextlvl-ingest = "nextlvl.cli:main"
```

- [ ] **Step 4: Run test to verify it passes**

Run: `pip install -e ".[dev]" && pytest tests/test_cli.py -v`
Expected: PASS (2 passed)

- [ ] **Step 5: Write deployment docs**

`README.md`:
```markdown
# nextlvl — Data Foundation

Phase 1 of the client-portfolio-request assistant: ingests daily
custodian holdings exports (emailed CSV/Excel attachments) into a
PostgreSQL database.

## Local setup

```bash
pip install -e ".[dev]"
cp .env.example .env   # fill in real values
alembic upgrade head
```

## Running

```bash
nextlvl-ingest             # normal run: fetch, load, log
nextlvl-ingest --dry-run   # parse and validate only, no DB writes
```

## Scheduled deployment

**Azure VM cron** — run daily at 07:00 UTC:

```
0 7 * * * cd /opt/nextlvl && /opt/nextlvl/.venv/bin/nextlvl-ingest >> /var/log/nextlvl-ingest.log 2>&1
```

**Azure Function (timer trigger)** — wrap `nextlvl.cli.main` in a
timer-triggered function with a daily CRON schedule
(`0 0 7 * * *`). The function wrapper itself is not part of this
phase; `main()` is already side-effect-free enough to call directly
from one with no changes.

## Testing

Requires Docker (for the ephemeral test PostgreSQL container):

```bash
pytest
```
```

- [ ] **Step 6: Commit**

```bash
git add src/nextlvl/cli.py tests/test_cli.py pyproject.toml README.md
git commit -m "feat: add CLI entrypoint and deployment docs"
```

---

## Post-plan note

This completes Phase 1. Phases 2-4 (SharePoint/Outlook content indexing, email intake + AI agent, and the human review/send workflow) are separate initiatives to be brainstormed individually, each building on the `clients`/`accounts` tables established here.
