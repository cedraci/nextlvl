import json

import httpx
import pytest

from nextlvl.agent.drafter import DraftingError, OllamaDrafter


def _drafter_with_transport(transport: httpx.MockTransport) -> OllamaDrafter:
    http_client = httpx.Client(base_url="http://localhost:11434", transport=transport)
    return OllamaDrafter(model="llama3.3:70b", http_client=http_client)


def test_draft_reply_returns_assistant_content():
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured["body"] = body
        return httpx.Response(
            200,
            json={"message": {"role": "assistant", "content": "Dear client, thank you for your enquiry."}},
        )

    drafter = _drafter_with_transport(httpx.MockTransport(handler))
    result = drafter.draft_reply(system_prompt="You are a helpful assistant.", user_prompt="What is my balance?")

    assert result == "Dear client, thank you for your enquiry."
    assert captured["body"]["model"] == "llama3.3:70b"
    assert captured["body"]["messages"] == [
        {"role": "system", "content": "You are a helpful assistant."},
        {"role": "user", "content": "What is my balance?"},
    ]
    assert captured["body"]["stream"] is False


def test_draft_reply_exposes_model_name():
    drafter = OllamaDrafter(model="llama3.3:70b")

    assert drafter.model == "llama3.3:70b"


def test_draft_reply_raises_on_empty_content():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(200, json={"message": {"role": "assistant", "content": ""}})

    drafter = _drafter_with_transport(httpx.MockTransport(handler))

    with pytest.raises(DraftingError, match="empty draft"):
        drafter.draft_reply(system_prompt="sys", user_prompt="user")

    assert call_count["n"] == 1


def test_draft_reply_retries_on_transient_5xx():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        if call_count["n"] < 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"message": {"role": "assistant", "content": "Recovered reply."}})

    drafter = _drafter_with_transport(httpx.MockTransport(handler))
    result = drafter.draft_reply(system_prompt="sys", user_prompt="user")

    assert result == "Recovered reply."
    assert call_count["n"] == 2


def test_draft_reply_raises_after_exhausting_retries():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(503)

    drafter = _drafter_with_transport(httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        drafter.draft_reply(system_prompt="sys", user_prompt="user")

    assert call_count["n"] == 3


def test_draft_reply_does_not_retry_on_non_retryable_4xx():
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        return httpx.Response(404)

    drafter = _drafter_with_transport(httpx.MockTransport(handler))

    with pytest.raises(httpx.HTTPStatusError):
        drafter.draft_reply(system_prompt="sys", user_prompt="user")

    assert call_count["n"] == 1
