import json

import httpx
import pytest

from nextlvl.indexing.embedder import EmbeddingError, OllamaEmbedder


def _embedder_with_transport(transport: httpx.MockTransport) -> OllamaEmbedder:
    http_client = httpx.Client(base_url="http://localhost:11434", transport=transport)
    return OllamaEmbedder(model="mxbai-embed-large", http_client=http_client)


def test_embed_batch_returns_vectors_for_each_text():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured["body"] = body
        return httpx.Response(
            200,
            json={"embeddings": [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]},
        )

    embedder = _embedder_with_transport(httpx.MockTransport(handler))
    result = embedder.embed_batch(["hello", "world"])

    assert result == [[0.1, 0.2, 0.3], [0.4, 0.5, 0.6]]
    assert captured["body"]["model"] == "mxbai-embed-large"
    assert captured["body"]["input"] == ["hello", "world"]


def test_embed_batch_returns_empty_list_for_empty_input():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(200, json={"embeddings": []})

    embedder = _embedder_with_transport(httpx.MockTransport(handler))
    result = embedder.embed_batch([])

    assert result == []
    assert call_count["n"] == 0


def test_embed_batch_raises_on_mismatched_embedding_count():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})

    embedder = _embedder_with_transport(httpx.MockTransport(handler))

    with pytest.raises(EmbeddingError, match="1 embeddings for 2 inputs"):
        embedder.embed_batch(["hello", "world"])


def test_embed_batch_retries_on_transient_5xx():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] < 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})

    embedder = _embedder_with_transport(httpx.MockTransport(handler))
    result = embedder.embed_batch(["hello"])

    assert result == [[0.1, 0.2]]
    assert call_count["n"] == 2


def test_embed_batch_raises_after_exhausting_retries():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    embedder = _embedder_with_transport(httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        embedder.embed_batch(["hello"])


def test_embed_batch_does_not_retry_on_non_retryable_4xx():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(404)

    embedder = _embedder_with_transport(httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        embedder.embed_batch(["hello"])

    assert call_count["n"] == 1
