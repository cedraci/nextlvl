from __future__ import annotations

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


class DraftingError(Exception):
    pass


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


draft_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=5),
    reraise=True,
)


class OllamaDrafter:
    def __init__(
        self,
        model: str,
        *,
        base_url: str = "http://localhost:11434",
        http_client: httpx.Client | None = None,
    ) -> None:
        self.model = model
        self._http = http_client or httpx.Client(base_url=base_url, timeout=120.0)

    @draft_retry
    def draft_reply(self, *, system_prompt: str, user_prompt: str) -> str:
        response = self._http.post(
            "/api/chat",
            json={
                "model": self.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "stream": False,
            },
        )
        response.raise_for_status()

        content = response.json().get("message", {}).get("content", "")
        if not content.strip():
            raise DraftingError("Ollama returned an empty draft")
        return content
