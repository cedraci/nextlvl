from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
import msal
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = ["https://graph.microsoft.com/.default"]


@dataclass(frozen=True)
class EmailAttachment:
    message_id: str
    file_name: str
    content: bytes


class GraphAuthError(Exception):
    pass


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


graph_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.1, min=0.1, max=1),
    reraise=True,
)


class GraphClient:
    def __init__(
        self,
        tenant_id: str,
        client_id: str,
        client_secret: str,
        mailbox: str,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._mailbox = mailbox
        self._http = http_client or httpx.Client(base_url=GRAPH_BASE_URL, timeout=30.0)
        self._msal_app = msal.ConfidentialClientApplication(
            client_id,
            authority=f"https://login.microsoftonline.com/{tenant_id}",
            client_credential=client_secret,
        )

    def _get_token(self) -> str:
        result = self._msal_app.acquire_token_for_client(scopes=GRAPH_SCOPE)
        if "access_token" not in result:
            raise GraphAuthError(
                f"Failed to acquire Graph token: {result.get('error_description', result)}"
            )
        return result["access_token"]

    @graph_retry
    def _request(self, method: str, path: str, headers: dict, **kwargs) -> httpx.Response:
        response = self._http.request(method, path, headers=headers, **kwargs)
        response.raise_for_status()
        return response

    def list_new_attachments(self, since: datetime) -> list[EmailAttachment]:
        token = self._get_token()
        headers = {"Authorization": f"Bearer {token}"}
        # `since` may arrive in any tzinfo (e.g. a psycopg-returned timestamptz
        # in the connection session's timezone, which isn't guaranteed to be
        # UTC). Convert explicitly before hardcoding the "Z" (UTC) suffix, or
        # the Graph API filter window shifts and can silently skip messages.
        since_iso = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        response = self._request(
            "GET",
            f"/users/{self._mailbox}/messages",
            headers,
            params={
                "$filter": f"receivedDateTime ge {since_iso} and hasAttachments eq true",
                "$select": "id,receivedDateTime,hasAttachments",
                "$orderby": "receivedDateTime asc",
            },
        )
        messages = response.json().get("value", [])

        attachments: list[EmailAttachment] = []
        for message in messages:
            message_id = message["id"]
            att_response = self._request(
                "GET", f"/users/{self._mailbox}/messages/{message_id}/attachments", headers
            )
            for attachment in att_response.json().get("value", []):
                if attachment.get("@odata.type") != "#microsoft.graph.fileAttachment":
                    continue
                content = base64.b64decode(attachment["contentBytes"])
                attachments.append(
                    EmailAttachment(message_id=message_id, file_name=attachment["name"], content=content)
                )
        return attachments

    def send_mail(self, *, to: str, subject: str, body: str) -> None:
        token = self._get_token()
        headers = {"Authorization": f"Bearer {token}"}
        payload = {
            "message": {
                "subject": subject,
                "body": {"contentType": "Text", "content": body},
                "toRecipients": [{"emailAddress": {"address": to}}],
            }
        }
        self._request("POST", f"/users/{self._mailbox}/sendMail", headers, json=payload)
