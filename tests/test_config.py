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
