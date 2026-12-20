"""Check the Qwen adapter against a fake Ollama server (no real model or network needed)."""
import json

import httpx
import pytest

from inspection_ocr.pipeline import StageError
from inspection_ocr.providers.qwen import DEFAULT_URL, read_image


# Every test starts with a key and a model set, and no custom address.
@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("QWEN_API_KEY", "test-key")
    monkeypatch.setenv("QWEN_MODEL", "configured-model")
    monkeypatch.delenv("QWEN_URL", raising=False)


def client_for(*responses):
    """A fake server that gives these replies in order and records every request."""
    replies = iter(responses)
    seen = []

    def handler(request):
        seen.append(request)
        return next(replies)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def ok(content, model="served-model"):
    """A successful reply in the OpenAI chat format that Ollama uses."""
    return httpx.Response(200, json={"model": model, "choices": [{"message": {"content": content}}]})


def test_sends_image_to_local_ollama_and_returns_model_and_answer():
    # The request goes to local Ollama with the model, the prompt and the image.
    client, seen = client_for(ok("hello"))
    model, content = read_image(b"png-bytes", "read it", client=client, sleep=lambda s: None)
    assert (model, content) == ("served-model", "hello")
    request = seen[0]
    assert str(request.url) == DEFAULT_URL
    body = json.loads(request.content)
    assert body["model"] == "configured-model" and body["temperature"] == 0
    parts = body["messages"][0]["content"]
    assert parts[0]["text"] == "read it"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert request.headers["authorization"] == "Bearer test-key"


def test_address_and_key_come_from_the_environment(monkeypatch):
    # In Docker, QWEN_URL points to the host; with no key set, a placeholder is sent.
    monkeypatch.setenv("QWEN_URL", "http://host.docker.internal:11434/v1/chat/completions")
    monkeypatch.delenv("QWEN_API_KEY")
    client, seen = client_for(ok("done"))
    read_image(b"x", "p", client=client, sleep=lambda s: None)
    assert str(seen[0].url) == "http://host.docker.internal:11434/v1/chat/completions"
    assert seen[0].headers["authorization"] == "Bearer ollama"


def test_temporary_errors_are_retried():
    # 503 and 429 are temporary, so the adapter waits and tries again.
    client, seen = client_for(httpx.Response(503), httpx.Response(429, headers={"retry-after": "1"}), ok("done"))
    _, content = read_image(b"x", "p", client=client, sleep=lambda s: None)
    assert content == "done" and len(seen) == 3


def test_persistent_failure_raises_stage_error():
    # After 4 failed attempts it stops with a clear error instead of hanging.
    client, _ = client_for(*[httpx.Response(503)] * 4)
    with pytest.raises(StageError):
        read_image(b"x", "p", client=client, sleep=lambda s: None)


def test_rejected_request_does_not_leak_the_key():
    # The error shows only the status code, never the response body or the key.
    client, _ = client_for(httpx.Response(401, text="bad key test-key"))
    with pytest.raises(StageError) as error:
        read_image(b"x", "p", client=client, sleep=lambda s: None)
    assert "test-key" not in str(error.value) and "401" in str(error.value)


def test_missing_model_raises_stage_error(monkeypatch):
    # Without QWEN_MODEL the adapter cannot know which Ollama model to use.
    monkeypatch.delenv("QWEN_MODEL")
    with pytest.raises(StageError):
        read_image(b"x", "p", sleep=lambda s: None)