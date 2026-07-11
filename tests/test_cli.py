from datetime import datetime, timedelta, timezone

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


def test_main_defaults_since_to_two_days_ago_when_no_prior_run(monkeypatch, fake_settings):
    captured = {}

    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: fake_settings))
    monkeypatch.setattr(cli, "make_session_factory", lambda url: (lambda: FakeSessionContext()))
    monkeypatch.setattr(cli, "GraphClient", lambda **kwargs: object())
    monkeypatch.setattr(cli, "get_last_successful_run_time", lambda session: None)

    def fake_run_pipeline(session, graph_client, *, since, ops_alert_email, dry_run):
        captured["since"] = since
        return []

    monkeypatch.setattr(cli, "run_pipeline", fake_run_pipeline)
    monkeypatch.setattr("sys.argv", ["nextlvl-ingest"])

    cli.main()

    # Assert that 'since' is timezone-aware
    assert captured["since"].tzinfo == timezone.utc

    # Assert that 'since' is approximately 2 days ago (allow 5 seconds tolerance)
    expected_since = datetime.now(timezone.utc) - timedelta(days=2)
    time_diff = abs((captured["since"] - expected_since).total_seconds())
    assert time_diff < 5, f"since={captured['since']}, expected ~{expected_since}, diff={time_diff}s"
