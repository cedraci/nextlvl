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
