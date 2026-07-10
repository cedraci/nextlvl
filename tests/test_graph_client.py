import base64
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from nextlvl.graph_client import EmailAttachment, GraphAuthError, GraphClient


# msal.ConfidentialClientApplication.__init__ always performs a live "tenant
# discovery" HTTP call (msal's own docstring: "We always do a tenant
# discovery"), independent of validate_authority/instance_discovery. This
# happens before acquire_token_for_client is ever invoked, so it isn't
# covered by monkeypatching that method alone. With the fictitious
# tenant_id="tenant" used below, this real call 400s with invalid_tenant
# even when network access is available, so it must be stubbed too.
_FAKE_OIDC_CONFIG = {
    "authorization_endpoint": "https://login.microsoftonline.com/tenant/oauth2/v2.0/authorize",
    "token_endpoint": "https://login.microsoftonline.com/tenant/oauth2/v2.0/token",
    "issuer": "https://login.microsoftonline.com/tenant/v2.0",
}


@pytest.fixture()
def mock_token(monkeypatch):
    monkeypatch.setattr(
        "msal.authority.tenant_discovery",
        lambda *args, **kwargs: _FAKE_OIDC_CONFIG,
    )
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


def test_list_new_attachments_converts_since_to_utc_before_filtering(mock_token):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            captured["filter"] = request.url.params["$filter"]
            return httpx.Response(200, json={"value": []})
        return httpx.Response(404)

    client = _client_with_transport(httpx.MockTransport(handler))
    # 10:00 in UTC+2 is 08:00 UTC. If `since` were rendered without first
    # converting to UTC, the filter would wrongly claim 10:00Z, shifting the
    # query window forward and risking skipped messages.
    non_utc_since = datetime(2026, 7, 6, 10, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    client.list_new_attachments(since=non_utc_since)

    assert "2026-07-06T08:00:00Z" in captured["filter"]
    assert "2026-07-06T10:00:00Z" not in captured["filter"]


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
        "msal.authority.tenant_discovery",
        lambda *args, **kwargs: _FAKE_OIDC_CONFIG,
    )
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
