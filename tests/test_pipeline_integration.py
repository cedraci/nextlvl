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

# msal.ConfidentialClientApplication.__init__ always performs a live "tenant
# discovery" HTTP call, independent of acquire_token_for_client. See
# tests/test_graph_client.py for the same gotcha; without stubbing this too,
# GraphClient() construction below would attempt a real network call.
_FAKE_OIDC_CONFIG = {
    "authorization_endpoint": "https://login.microsoftonline.com/tenant/oauth2/v2.0/authorize",
    "token_endpoint": "https://login.microsoftonline.com/tenant/oauth2/v2.0/token",
    "issuer": "https://login.microsoftonline.com/tenant/v2.0",
}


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
        "msal.authority.tenant_discovery",
        lambda *args, **kwargs: _FAKE_OIDC_CONFIG,
    )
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
