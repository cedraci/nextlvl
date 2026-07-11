import pytest

from nextlvl import agent_cli
from nextlvl.config import Settings


@pytest.fixture()
def fake_settings():
    return Settings(
        database_url="postgresql://x",
        graph_tenant_id="t",
        graph_client_id="c",
        graph_client_secret="s",
        custodian_mailbox="custodian@company.com",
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


def test_main_wires_settings_into_run_full_enquiry_sync(monkeypatch, fake_settings):
    captured = {}

    monkeypatch.setattr(Settings, "from_env", classmethod(lambda cls: fake_settings))
    monkeypatch.setattr(agent_cli, "make_session_factory", lambda url: (lambda: FakeSessionContext()))

    def fake_graph_delta_client(**kwargs):
        captured["delta_client_kwargs"] = kwargs
        return object()

    def fake_ollama_embedder(**kwargs):
        captured["embedder_kwargs"] = kwargs
        return object()

    def fake_ollama_drafter(**kwargs):
        captured["drafter_kwargs"] = kwargs
        return object()

    def fake_graph_client(**kwargs):
        captured["alert_client_kwargs"] = kwargs
        return object()

    monkeypatch.setattr(agent_cli, "GraphDeltaClient", fake_graph_delta_client)
    monkeypatch.setattr(agent_cli, "OllamaEmbedder", fake_ollama_embedder)
    monkeypatch.setattr(agent_cli, "OllamaDrafter", fake_ollama_drafter)
    monkeypatch.setattr(agent_cli, "GraphClient", fake_graph_client)

    def fake_run_full_enquiry_sync(session, delta_client, embedder, drafter, alert_client, ops_alert_email):
        captured["ops_alert_email"] = ops_alert_email

    def fake_check_pending_outcomes(session, delta_client):
        captured["outcome_check_ran"] = True

    monkeypatch.setattr(agent_cli, "run_full_enquiry_sync", fake_run_full_enquiry_sync)
    monkeypatch.setattr(agent_cli, "check_pending_outcomes", fake_check_pending_outcomes)

    agent_cli.main()

    assert captured["ops_alert_email"] == "ops@company.com"
    assert captured["outcome_check_ran"] is True
    assert captured["drafter_kwargs"] == {"model": "llama3.3:70b", "base_url": "http://localhost:11434"}
    assert captured["embedder_kwargs"] == {"model": "mxbai-embed-large", "base_url": "http://localhost:11434"}
    assert captured["delta_client_kwargs"] == {"tenant_id": "t", "client_id": "c", "client_secret": "s"}
    assert captured["alert_client_kwargs"] == {
        "tenant_id": "t", "client_id": "c", "client_secret": "s", "mailbox": "alerts@company.com",
    }
