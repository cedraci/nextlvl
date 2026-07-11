from __future__ import annotations

import httpx
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential


class EmbeddingError(Exception):
    pass


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, httpx.TransportError):
        return True
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return False


embed_retry = retry(
    retry=retry_if_exception(_is_retryable),
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=0.5, min=0.5, max=5),
    reraise=True,
)


class OllamaEmbedder:
    def __init__(
        self,
        model: str,
        *,
        base_url: str = "http://localhost:11434",
        http_client: httpx.Client | None = None,
    ) -> None:
        self._model = model
        self._http = http_client or httpx.Client(base_url=base_url, timeout=60.0)

    @embed_retry
    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []

        response = self._http.post("/api/embed", json={"model": self._model, "input": texts})
        response.raise_for_status()

        embeddings = response.json().get("embeddings")
        if embeddings is None or len(embeddings) != len(texts):
            got = len(embeddings) if embeddings is not None else 0
            raise EmbeddingError(f"Ollama returned {got} embeddings for {len(texts)} inputs")
        return embeddings
