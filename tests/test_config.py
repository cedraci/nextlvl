import pytest

from nextlvl.config import Settings


REQUIRED_VARS = {
    "DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db",
    "GRAPH_TENANT_ID": "tenant-123",
    "GRAPH_CLIENT_ID": "client-123",
    "GRAPH_CLIENT_SECRET": "secret-123",
    "CUSTODIAN_MAILBOX": "custodian@company.com",
    "OPS_ALERT_EMAIL": "ops@company.com",
    "OLLAMA_EMBEDDING_MODEL": "mxbai-embed-large",
    "OLLAMA_DRAFTING_MODEL": "llama3.3:70b",
    "ALERT_SENDER_MAILBOX": "alerts@company.com",
}


def test_from_env_builds_settings(monkeypatch):
    for key, value in REQUIRED_VARS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)

    settings = Settings.from_env()

    assert settings.database_url == REQUIRED_VARS["DATABASE_URL"]
    assert settings.graph_tenant_id == REQUIRED_VARS["GRAPH_TENANT_ID"]
    assert settings.custodian_mailbox == REQUIRED_VARS["CUSTODIAN_MAILBOX"]
    assert settings.ops_alert_email == REQUIRED_VARS["OPS_ALERT_EMAIL"]
    assert settings.ollama_embedding_model == REQUIRED_VARS["OLLAMA_EMBEDDING_MODEL"]
    assert settings.ollama_drafting_model == REQUIRED_VARS["OLLAMA_DRAFTING_MODEL"]
    assert settings.alert_sender_mailbox == REQUIRED_VARS["ALERT_SENDER_MAILBOX"]
    assert settings.ollama_base_url == "http://localhost:11434"


def test_from_env_uses_explicit_ollama_base_url_when_set(monkeypatch):
    for key, value in REQUIRED_VARS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://gpu-server:11434")

    settings = Settings.from_env()

    assert settings.ollama_base_url == "http://gpu-server:11434"


def test_from_env_raises_on_missing_var(monkeypatch):
    for key, value in REQUIRED_VARS.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GRAPH_CLIENT_SECRET")

    with pytest.raises(RuntimeError, match="GRAPH_CLIENT_SECRET"):
        Settings.from_env()
