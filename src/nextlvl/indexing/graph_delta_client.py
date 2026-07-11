from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
import msal
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = ["https://graph.microsoft.com/.default"]


class GraphDeltaAuthError(Exception):
    pass


class GraphDeltaSyncError(Exception):
    pass


@dataclass(frozen=True)
class DeltaItem:
    item_id: str
    deleted: bool
    raw: dict


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


graph_delta_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=5),
    reraise=True,
)


class GraphDeltaClient:
    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._http = http_client or httpx.Client(base_url=GRAPH_BASE_URL, timeout=30.0)
        self._msal_app = msal.ConfidentialClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            client_credential=client_secret,
        )

    def _get_token(self) -> str:
        result = self._msal_app.acquire_token_for_client(scopes=GRAPH_SCOPE)
        if "access_token" not in result:
            raise GraphDeltaAuthError(
                f"Failed to acquire Graph token: {result.get('error_description', result)}"
            )
        return result["access_token"]

    @graph_delta_retry
    def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        headers = kwargs.pop("headers", {})
        headers["Authorization"] = f"Bearer {self._get_token()}"
        response = self._http.request(method, url, headers=headers, **kwargs)
        response.raise_for_status()
        return response

    def _delta_paginate(self, start_url: str) -> tuple[list[DeltaItem], str]:
        items: list[DeltaItem] = []
        url: str | None = start_url
        new_delta_token = ""

        while url:
            response = self._request("GET", url)
            payload = response.json()
            for raw in payload.get("value", []):
                items.append(DeltaItem(item_id=raw["id"], deleted="@removed" in raw, raw=raw))

            if "@odata.nextLink" in payload:
                url = payload["@odata.nextLink"]
            elif "@odata.deltaLink" in payload:
                new_delta_token = payload["@odata.deltaLink"]
                url = None
            else:
                raise GraphDeltaSyncError(
                    f"Graph delta response for {start_url!r} had neither "
                    "@odata.nextLink nor @odata.deltaLink; refusing to return "
                    "an empty delta token that could be persisted as if the "
                    "sync succeeded"
                )

        return items, new_delta_token

    def _list_paginate(self, start_url: str, params: dict | None = None) -> list[dict]:
        items: list[dict] = []
        url: str | None = start_url
        first_request = True

        while url:
            response = self._request("GET", url, params=params if first_request else None)
            first_request = False
            payload = response.json()
            items.extend(payload.get("value", []))
            url = payload.get("@odata.nextLink")

        return items

    def list_mail_users(self) -> list[str]:
        users = self._list_paginate("/users", params={"$select": "mail", "$filter": "mail ne null"})
        return [u["mail"] for u in users if u.get("mail")]

    def list_sharepoint_sites(self) -> list[str]:
        sites = self._list_paginate("/sites", params={"search": "*"})
        return [s["id"] for s in sites]

    def sync_mailbox_messages(
        self, mailbox: str, delta_token: str | None
    ) -> tuple[list[DeltaItem], str]:
        start_url = delta_token or f"/users/{mailbox}/mailFolders/inbox/messages/delta"
        return self._delta_paginate(start_url)

    def sync_site_drive_items(
        self, site_id: str, delta_token: str | None
    ) -> tuple[list[DeltaItem], str]:
        start_url = delta_token or f"/sites/{site_id}/drive/root/delta"
        return self._delta_paginate(start_url)

    def download_message(self, mailbox: str, message_id: str) -> tuple[str, str]:
        # Without this header Graph returns body.content as HTML by default,
        # which then flows unmodified into the chunker, embedder, and
        # content_tsv full-text column, polluting both the vector and keyword
        # indexes with markup instead of clean text.
        response = self._request(
            "GET",
            f"/users/{mailbox}/messages/{message_id}",
            params={"$select": "subject,body"},
            headers={"Prefer": 'outlook.body-content-type="text"'},
        )
        payload = response.json()
        return payload.get("subject", ""), payload.get("body", {}).get("content", "")

    def download_drive_item_content(self, site_id: str, item_id: str) -> bytes:
        response = self._request("GET", f"/sites/{site_id}/drive/items/{item_id}/content")
        return response.content

    def create_draft_reply(self, mailbox: str, message_id: str, body_text: str) -> str:
        reply = self._request(
            "POST", f"/users/{mailbox}/messages/{message_id}/createReply"
        ).json()
        draft_id = reply["id"]
        self._request(
            "PATCH",
            f"/users/{mailbox}/messages/{draft_id}",
            json={"body": {"contentType": "Text", "content": body_text}},
        )
        return draft_id

    def get_message(self, mailbox: str, message_id: str) -> dict | None:
        try:
            response = self._request(
                "GET",
                f"/users/{mailbox}/messages/{message_id}",
                params={"$select": "id,isDraft,conversationId,body"},
                # Without this header Graph returns body.content as HTML by
                # default, which would make the outcome checker's plain-text
                # comparison against EnquiryDraft.draft_text (also plain
                # text) almost always mismatch.
                headers={"Prefer": 'outlook.body-content-type="text"'},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return None
            raise
        return response.json()

    def find_sent_message_in_conversation(
        self, mailbox: str, conversation_id: str, sent_after: datetime
    ) -> dict | None:
        sent_after_iso = sent_after.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        response = self._request(
            "GET",
            f"/users/{mailbox}/mailFolders/sentitems/messages",
            params={
                "$filter": f"conversationId eq '{conversation_id}' and sentDateTime ge {sent_after_iso}",
                "$select": "id,body,sentDateTime",
                "$orderby": "sentDateTime asc",
                "$top": "1",
            },
            # Same rationale as get_message above: keep the body as plain
            # text so it can be compared directly against draft_text.
            headers={"Prefer": 'outlook.body-content-type="text"'},
        )
        messages = response.json().get("value", [])
        return messages[0] if messages else None
