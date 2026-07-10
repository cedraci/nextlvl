from __future__ import annotations

import hashlib
import time
from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select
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

    session.execute(
        pg_insert(IngestionRun)
        .values(
            source_message_id=source_message_id,
            file_name=file_name,
            file_hash=file_hash,
            status="success",
            rows_loaded=len(rows),
        )
        .on_conflict_do_update(
            index_elements=[IngestionRun.file_hash],
            set_={
                "status": "success",
                "rows_loaded": len(rows),
                "error_message": None,
                "source_message_id": source_message_id,
                "file_name": file_name,
                "run_at": func.now(),
            },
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
    session.execute(
        pg_insert(IngestionRun)
        .values(
            source_message_id=source_message_id,
            file_name=file_name,
            file_hash=file_hash,
            status="failed",
            error_message=error_message,
        )
        .on_conflict_do_update(
            index_elements=[IngestionRun.file_hash],
            set_={
                "status": "failed",
                "rows_loaded": None,
                "error_message": error_message,
                "source_message_id": source_message_id,
                "file_name": file_name,
                "run_at": func.now(),
            },
        )
    )
    session.commit()
