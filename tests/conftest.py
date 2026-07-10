from __future__ import annotations

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from testcontainers.postgres import PostgresContainer

from nextlvl.db.models import Base


@pytest.fixture(scope="session")
def postgres_container():
    # driver="psycopg" (psycopg 3) matches the project's actual DB dependency
    # (psycopg[binary], see pyproject.toml); psycopg2 is not installed.
    with PostgresContainer("pgvector/pgvector:pg16", driver="psycopg") as container:
        yield container


@pytest.fixture(scope="session")
def engine(postgres_container):
    url = postgres_container.get_connection_url()
    eng = create_engine(url, future=True)
    with eng.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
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
