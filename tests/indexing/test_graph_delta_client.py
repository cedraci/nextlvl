from datetime import datetime, timezone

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


def test_create_draft_reply_creates_then_patches_body(mock_token):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, str(request.url)))
        if request.method == "POST" and request.url.path.endswith("/createReply"):
            return httpx.Response(201, json={"id": "draft-msg-1"})
        if request.method == "PATCH":
            return httpx.Response(200, json={"id": "draft-msg-1"})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    client = _client_with_transport(httpx.MockTransport(handler))
    draft_id = client.create_draft_reply("alice@company.com", "msg-1", "Thanks for reaching out.")

    assert draft_id == "draft-msg-1"
    assert calls[0][0] == "POST"
    assert calls[0][1].endswith("/users/alice@company.com/messages/msg-1/createReply")
    assert calls[1][0] == "PATCH"
    assert calls[1][1].endswith("/users/alice@company.com/messages/draft-msg-1")


def test_get_message_returns_payload_when_found(mock_token):
    captured_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(request)
        return httpx.Response(
            200, json={"id": "msg-1", "isDraft": True, "conversationId": "conv-1", "body": {"content": "hi"}}
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.get_message("alice@company.com", "msg-1")

    assert result == {"id": "msg-1", "isDraft": True, "conversationId": "conv-1", "body": {"content": "hi"}}
    # Without this header Graph defaults to returning body.content as HTML,
    # which would make the outcome checker's plain-text comparison against
    # EnquiryDraft.draft_text almost always mismatch.
    assert captured_requests[0].headers["prefer"] == 'outlook.body-content-type="text"'


def test_get_message_returns_none_on_404(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"message": "not found"}})

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.get_message("alice@company.com", "missing-msg")

    assert result is None


def test_get_message_propagates_non_404_error(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"error": {"message": "forbidden"}})

    client = _client_with_transport(httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        client.get_message("alice@company.com", "msg-1")


def test_find_sent_message_in_conversation_returns_first_match(mock_token):
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["headers"] = request.headers
        return httpx.Response(
            200,
            json={"value": [{"id": "sent-1", "body": {"content": "Sent reply text"}, "sentDateTime": "2026-07-11T10:00:00Z"}]},
        )

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.find_sent_message_in_conversation(
        "alice@company.com", "conv-1", datetime(2026, 7, 11, tzinfo=timezone.utc)
    )

    assert result == {"id": "sent-1", "body": {"content": "Sent reply text"}, "sentDateTime": "2026-07-11T10:00:00Z"}
    assert "conv-1" in captured["url"]
    assert "sentitems" in captured["url"]
    # Same rationale as get_message/download_message: force plain text so it
    # can be compared directly against the (plain-text) draft body.
    assert captured["headers"]["prefer"] == 'outlook.body-content-type="text"'


def test_find_sent_message_in_conversation_returns_none_when_no_match(mock_token):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": []})

    client = _client_with_transport(httpx.MockTransport(handler))
    result = client.find_sent_message_in_conversation(
        "alice@company.com", "conv-1", datetime(2026, 7, 11, tzinfo=timezone.utc)
    )

    assert result is None
