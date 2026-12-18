import json

import httpx
import pytest

from inspection_ocr.pipeline import StageError
from inspection_ocr.providers.groq import read_image


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setenv("GROQ_MODEL", "configured-model")


def client_for(*responses):
    replies = iter(responses)
    seen = []

    def handler(request):
        seen.append(request)
        return next(replies)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def ok(content, model="served-model"):
    return httpx.Response(200, json={"model": model, "choices": [{"message": {"content": content}}]})


def test_sends_image_and_returns_model_and_answer():
    client, seen = client_for(ok("hello"))
    model, content = read_image(b"png-bytes", "read it", client=client, sleep=lambda s: None)
    assert (model, content) == ("served-model", "hello")
    request = seen[0]
    body = json.loads(request.content)
    assert body["model"] == "configured-model" and body["temperature"] == 0
    parts = body["messages"][0]["content"]
    assert parts[0]["text"] == "read it"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert request.headers["authorization"] == "Bearer test-key"


def test_temporary_errors_are_retried():
    client, seen = client_for(httpx.Response(503), httpx.Response(429, headers={"retry-after": "1"}), ok("done"))
    _, content = read_image(b"x", "p", client=client, sleep=lambda s: None)
    assert content == "done" and len(seen) == 3


def test_persistent_failure_raises_stage_error():
    client, _ = client_for(*[httpx.Response(503)] * 4)
    with pytest.raises(StageError):
        read_image(b"x", "p", client=client, sleep=lambda s: None)


def test_rejected_request_does_not_leak_the_key():
    client, _ = client_for(httpx.Response(401, text="bad key test-key"))
    with pytest.raises(StageError) as error:
        read_image(b"x", "p", client=client, sleep=lambda s: None)
    assert "test-key" not in str(error.value) and "401" in str(error.value)


def test_missing_settings_raise_stage_error(monkeypatch):
    monkeypatch.delenv("GROQ_MODEL")
    with pytest.raises(StageError):
        read_image(b"x", "p", sleep=lambda s: None)