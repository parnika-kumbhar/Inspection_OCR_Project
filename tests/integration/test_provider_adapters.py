import httpx
import pytest

from inspection_ocr.pipeline import StageError
from inspection_ocr.providers.azure import analyze_image

ENDPOINT = "https://example.cognitiveservices.azure.com"


def fake_azure(poll_replies):
    replies = iter(poll_replies)

    def handler(request):
        if request.method == "POST":
            return httpx.Response(202, headers={"Operation-Location": ENDPOINT + "/operations/1"})
        return httpx.Response(200, json=next(replies))

    return httpx.Client(transport=httpx.MockTransport(handler))


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("AZURE_ENDPOINT", ENDPOINT)
    monkeypatch.setenv("AZURE_KEY", "test-key")


def test_polls_until_succeeded():
    client = fake_azure([{"status": "running"}, {"status": "succeeded", "analyzeResult": {}}])
    result = analyze_image(b"png", client=client, sleep=lambda seconds: None)
    assert result["status"] == "succeeded"


def test_failed_analysis_raises_stage_error():
    client = fake_azure([{"status": "failed"}])
    with pytest.raises(StageError):
        analyze_image(b"png", client=client, sleep=lambda seconds: None)


def test_missing_settings_raise_stage_error(monkeypatch):
    monkeypatch.delenv("AZURE_KEY")
    with pytest.raises(StageError):
        analyze_image(b"png", sleep=lambda seconds: None)