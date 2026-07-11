import httpx
import pytest

from nextlvl.indexing.graph_delta_client import (
    DeltaItem,
    GraphDeltaAuthError,
    GraphDeltaClient,
    GraphDeltaSyncError,
)


# msal.ConfidentialClientApplication.__init__ always performs a live "tenant
# discovery" HTTP call, independent of acquire_token_for_client. With the
# fictitious tenant_id="t" used below, this real call 400s with
# invalid_tenant even when network access is available, so it must be
# stubbed too. Copied verbatim from tests/test_graph_client.py (Phase 1).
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


def _client_with_transport(transport: httpx.MockTransport) -> GraphDeltaClient:
    http_client = httpx.Client(base_url="https://graph.microsoft.com/v1.0", transport=transport)
    return GraphDeltaClient(tenant_id="t", client_id="c", client_secret="s", http_client=http_client)


def test_list_mail_users_filters_out_users_without_mail(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"value": [{"mail": "alice@company.com"}, {"mail": None}, {"mail": "bob@company.com"}]},
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.list_mail_users()

    assert result == ["alice@company.com", "bob@company.com"]


def test_list_mail_users_follows_next_link_across_pages(mock_token):
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "value": [{"mail": "alice@company.com"}],
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/users?page=2",
                },
            )
        return httpx.Response(200, json={"value": [{"mail": "bob@company.com"}]})

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.list_mail_users()

    assert call_count["n"] == 2
    assert result == ["alice@company.com", "bob@company.com"]


def test_list_sharepoint_sites_returns_site_ids(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": [{"id": "site-1"}, {"id": "site-2"}]})

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.list_sharepoint_sites()

    assert result == ["site-1", "site-2"]


def test_sync_mailbox_messages_paginates_and_returns_delta_link(mock_token):
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "value": [{"id": "msg-1"}],
                    "@odata.nextLink": "https://graph.microsoft.com/v1.0/users/alice@company.com/mailFolders/inbox/messages/delta?page=2",
                },
            )
        return httpx.Response(
            200,
            json={
                "value": [{"id": "msg-2", "@removed": {"reason": "deleted"}}],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/users/alice@company.com/mailFolders/inbox/messages/delta?token=abc",
            },
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    items, new_token = client.sync_mailbox_messages("alice@company.com", delta_token=None)

    assert call_count["n"] == 2
    assert [i.item_id for i in items] == ["msg-1", "msg-2"]
    assert items[0].deleted is False
    assert items[1].deleted is True
    assert new_token == (
        "https://graph.microsoft.com/v1.0/users/alice@company.com/mailFolders/inbox/messages/delta?token=abc"
    )


def test_sync_mailbox_messages_resumes_from_stored_delta_token(mock_token):
    requested_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        return httpx.Response(
            200, json={"value": [], "@odata.deltaLink": "https://graph.microsoft.com/v1.0/next-token"}
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    stored_token = (
        "https://graph.microsoft.com/v1.0/users/alice@company.com/mailFolders/inbox/messages/delta?token=old"
    )
    client.sync_mailbox_messages("alice@company.com", delta_token=stored_token)

    assert requested_urls == [stored_token]


def test_sync_site_drive_items_returns_items(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "value": [{"id": "file-1"}],
                "@odata.deltaLink": "https://graph.microsoft.com/v1.0/sites/site-1/drive/root/delta?token=xyz",
            },
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    items, new_token = client.sync_site_drive_items("site-1", delta_token=None)

    assert [i.item_id for i in items] == ["file-1"]
    assert new_token.endswith("token=xyz")


def test_download_message_returns_subject_and_body(mock_token):
    captured_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200, json={"subject": "Portfolio question", "body": {"content": "What's my balance?"}}
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    subject, body = client.download_message("alice@company.com", "msg-1")

    assert subject == "Portfolio question"
    assert body == "What's my balance?"
    # Without this header Graph defaults to returning body.content as HTML,
    # which would pollute the vector/keyword search indexes with markup.
    assert captured_requests[0].headers["prefer"] == 'outlook.body-content-type="text"'


def test_download_drive_item_content_returns_raw_bytes(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"%PDF-1.4 fake pdf bytes")

    client = _client_with_transport(httpx.MockTransport(handler))
    content = client.download_drive_item_content("site-1", "file-1")

    assert content == b"%PDF-1.4 fake pdf bytes"


def test_get_token_raises_graph_delta_auth_error_on_failure(monkeypatch):
    monkeypatch.setattr(
        "msal.authority.tenant_discovery",
        lambda *args, **kwargs: _FAKE_OIDC_CONFIG,
    )
    monkeypatch.setattr(
        "msal.ConfidentialClientApplication.acquire_token_for_client",
        lambda self, scopes: {"error": "invalid_client", "error_description": "bad secret"},
    )
    client = _client_with_transport(httpx.MockTransport(lambda r: httpx.Response(200, json={"value": []})))

    with pytest.raises(GraphDeltaAuthError, match="bad secret"):
        client.list_mail_users()


def test_sync_mailbox_messages_raises_on_malformed_final_page(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": [{"id": "msg-1"}]})

    client = _client_with_transport(httpx.MockTransport(handler))

    with pytest.raises(GraphDeltaSyncError, match="neither @odata.nextLink nor @odata.deltaLink"):
        client.sync_mailbox_messages("alice@company.com", delta_token=None)


def test_delta_sync_retries_on_transient_5xx(mock_token):
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] < 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"value": [], "@odata.deltaLink": "https://graph.microsoft.com/v1.0/tok"})

    client = _client_with_transport(httpx.MockTransport(handler))
    items, token = client.sync_mailbox_messages("alice@company.com", delta_token=None)

    assert items == []
    assert call_count["n"] == 2
