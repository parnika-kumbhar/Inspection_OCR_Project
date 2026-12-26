"""Check the Qwen OCR adapter against a fake Ollama server (no real model or network needed)."""
import json
from io import BytesIO

import httpx
import pytest
from PIL import Image

from inspection_ocr.pipeline import StageError
from inspection_ocr.pipeline.ocr import normalize_azure
from inspection_ocr.providers.qwen_ocr import DEFAULT_URL, PROMPT, analyze_image


# Every test starts with an OCR model set and no custom address or key.
@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setenv("QWEN_OCR_MODEL", "ocr-model")
    monkeypatch.delenv("QWEN_URL", raising=False)
    monkeypatch.delenv("QWEN_API_KEY", raising=False)


def page(width=1000, height=2000):
    """A blank PNG page. 1000 x 2000 px makes the 0-1000 grid easy to check: x stays, y doubles."""
    buffer = BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def client_for(*responses):
    """A fake server that gives these replies in order and records every request."""
    replies = iter(responses)
    seen = []

    def handler(request):
        seen.append(request)
        return next(replies)

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def ok(content, finish_reason="stop"):
    """A successful reply in the OpenAI chat format that Ollama uses."""
    choice = {"message": {"content": content}, "finish_reason": finish_reason}
    return httpx.Response(200, json={"model": "served-model", "choices": [choice]})


# A small answer: one word and a 2 x 2 table, with the value 10480 kept exactly as read.
ANSWER = {
    "words": [{"text": "10480", "bbox_2d": [540, 180, 640, 200]}],
    "tables": [{"cells": [
        {"row": 0, "column": 0, "text": "Item", "bbox_2d": [100, 150, 300, 180]},
        {"row": 0, "column": 1, "text": "1", "bbox_2d": [500, 150, 700, 180]},
        {"row": 1, "column": 0, "text": "7", "bbox_2d": [100, 180, 300, 210]},
        {"row": 1, "column": 1, "text": "10480", "bbox_2d": [500, 180, 700, 210]},
    ]}],
}


def run_adapter(answer_text, **kwargs):
    client, seen = client_for(ok(answer_text, **kwargs))
    return analyze_image(page(), client=client, sleep=lambda s: None), seen


def test_sends_page_and_prompt_to_local_ollama():
    # The request goes to local Ollama with the OCR model, the OCR prompt and the page image.
    _, seen = run_adapter(json.dumps(ANSWER))
    request = seen[0]
    assert str(request.url) == DEFAULT_URL
    body = json.loads(request.content)
    assert body["model"] == "ocr-model" and body["temperature"] == 0
    parts = body["messages"][0]["content"]
    assert parts[0]["text"] == PROMPT
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")
    assert request.headers["authorization"] == "Bearer ollama"


def test_answer_becomes_azure_shape_with_pixel_boxes():
    # 0-1000 boxes become pixel polygons on the 1000 x 2000 page, in Azure's corner order.
    result, _ = run_adapter(json.dumps(ANSWER))
    analyze = result["analyzeResult"]
    page_info = analyze["pages"][0]
    assert (page_info["width"], page_info["height"]) == (1000, 2000)
    assert page_info["words"][0] == {
        "content": "10480", "polygon": [540, 360, 640, 360, 640, 400, 540, 400], "confidence": None,
    }
    cell = analyze["tables"][0]["cells"][3]
    assert (cell["rowIndex"], cell["columnIndex"], cell["content"]) == (1, 1, "10480")
    assert cell["boundingRegions"][0]["polygon"] == [500, 360, 700, 360, 700, 420, 500, 420]
    # Qwen's own answer is kept as raw evidence, and nothing was skipped.
    assert result["qwenRaw"]["model"] == "served-model"
    assert json.loads(result["qwenRaw"]["content"]) == ANSWER
    assert result["qwenProblems"] == []


def test_result_gives_the_same_candidates_as_azure():
    # The existing normalize_azure() reads the result unchanged: same ids, raw text and boxes.
    result, _ = run_adapter(json.dumps(ANSWER))
    candidates, problems = normalize_azure(result, page_number=1)
    assert problems == []
    cell = candidates["ocr-p1-t0-r1-c1"]
    assert cell.raw_text == "10480" and cell.kind == "table_cell" and cell.confidence is None
    assert (cell.table_id, cell.row_index, cell.column_index) == ("t0", 1, 1)
    assert cell.evidence.box.x0 == pytest.approx(0.5) and cell.evidence.box.y0 == pytest.approx(0.18)
    assert candidates["ocr-p1-w0"].kind == "token"


def test_answer_inside_code_fences_is_accepted():
    # Models often wrap JSON in ``` fences; the adapter takes the JSON object inside.
    result, _ = run_adapter("```json\n" + json.dumps(ANSWER) + "\n```")
    assert result["analyzeResult"]["tables"][0]["cells"][3]["content"] == "10480"


def test_bad_items_are_reported_not_dropped_silently():
    # A number instead of a string would lose trailing zeros (104.80 -> 104.8), so it is refused.
    answer = {
        "words": [{"text": 104.80, "bbox_2d": [1, 1, 2, 2]}, {"text": "ok", "bbox_2d": [5, 5, 1, 1]}],
        "tables": [{"cells": [{"row": 0, "column": 0, "text": "7"}]}],
    }
    result, _ = run_adapter(json.dumps(answer))
    assert result["analyzeResult"]["pages"][0]["words"] == []
    assert result["analyzeResult"]["tables"][0]["cells"] == []
    assert len(result["qwenProblems"]) == 3


@pytest.mark.parametrize(("content", "finish_reason"), [
    ("I can see a table with numbers.", "stop"),     # not JSON at all
    ('{"words": [{"text": "1"', "length"),           # cut off before the end of the page
])
def test_unusable_answer_raises_stage_error(content, finish_reason):
    with pytest.raises(StageError):
        run_adapter(content, finish_reason=finish_reason)


def test_temporary_errors_are_retried():
    # 503 and 429 are temporary, so the adapter waits and tries again.
    client, seen = client_for(httpx.Response(503), httpx.Response(429), ok(json.dumps(ANSWER)))
    analyze_image(page(), client=client, sleep=lambda s: None)
    assert len(seen) == 3


def test_persistent_failure_raises_stage_error():
    # After 4 failed attempts it stops with a clear error instead of hanging.
    client, _ = client_for(*[httpx.Response(503)] * 4)
    with pytest.raises(StageError):
        analyze_image(page(), client=client, sleep=lambda s: None)


def test_rejected_request_does_not_leak_the_key(monkeypatch):
    # The error shows only the status code, never the response body or the key.
    monkeypatch.setenv("QWEN_API_KEY", "test-key")
    client, _ = client_for(httpx.Response(401, text="bad key test-key"))
    with pytest.raises(StageError) as error:
        analyze_image(page(), client=client, sleep=lambda s: None)
    assert "test-key" not in str(error.value) and "401" in str(error.value)


def test_missing_model_raises_stage_error(monkeypatch):
    # Without QWEN_OCR_MODEL the adapter cannot know which Ollama model to use.
    monkeypatch.delenv("QWEN_OCR_MODEL")
    with pytest.raises(StageError):
        analyze_image(page(), sleep=lambda s: None)


def test_unreadable_image_raises_stage_error():
    # Broken image bytes are refused before anything is sent to the model.
    client, seen = client_for()
    with pytest.raises(StageError):
        analyze_image(b"not an image", client=client, sleep=lambda s: None)
    assert seen == []