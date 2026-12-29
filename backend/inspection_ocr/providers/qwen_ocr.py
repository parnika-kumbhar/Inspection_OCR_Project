"""Read a whole page image with the local Qwen vision model, served by Ollama, and return
the words and table cells in the same shape as an Azure Layout result."""
import base64
import io
import json
import os
import time

import httpx
from PIL import Image

from ..pipeline import StageError

# Ollama's OpenAI-compatible endpoint on the same machine.
# Inside Docker, set QWEN_URL=http://host.docker.internal:11434/v1/chat/completions instead.
DEFAULT_URL = "http://localhost:11434/v1/chat/completions"
# A whole page on a local CPU can take several minutes, much longer than one cell crop.
TIMEOUT = httpx.Timeout(900.0)
RETRYABLE = {408, 429, 500, 502, 503, 504}
# A full page lists many words and cells, so allow a long answer.
MAX_TOKENS = 8192
# Qwen3-VL gives box corners on a 0-1000 grid, whatever the image size.
GRID = 1000

PROMPT = (
    "You are an OCR engine for an inspection report page.\n"
    "List every printed or handwritten word on the page, and every cell of every table.\n"
    "Rules:\n"
    "- Copy text exactly as it appears. Do not correct, round, reformat, translate or guess.\n"
    "  Keep every digit, decimal point, sign, leading zero and trailing zero.\n"
    "- Every text value is a JSON string, never a number.\n"
    "- bbox_2d is [x1, y1, x2, y2]: the top-left and bottom-right corners of the text,\n"
    "  on a 0-1000 grid across the image width and height.\n"
    "- Table rows and columns count from 0, starting at the top-left cell.\n"
    "- An empty table cell has text \"\".\n"
    "Reply with only this JSON and nothing else:\n"
    '{"words": [{"text": "...", "bbox_2d": [x1, y1, x2, y2]}],\n'
    ' "tables": [{"cells": [{"row": 0, "column": 0, "text": "...", "bbox_2d": [x1, y1, x2, y2]}]}]}'
)


def settings():
    # Credentials and addresses come from the runtime environment (README rule).
    url = os.getenv("QWEN_URL") or DEFAULT_URL
    # Ollama ignores the key, but the OpenAI-style header still needs a value.
    key = os.getenv("QWEN_API_KEY") or "ollama"
    # A separate model setting from the block 10 fallback, so OCR can use a larger model.
    model = os.getenv("QWEN_OCR_MODEL")
    if not model:
        raise StageError("Qwen OCR is not configured. Set QWEN_OCR_MODEL to the Ollama model name.")
    return url, key, model


def image_size(data):
    """Pixel width and height of the page image, needed to turn 0-1000 boxes into pixels."""
    try:
        with Image.open(io.BytesIO(data)) as image:
            return image.size
    except (OSError, ValueError):
        raise StageError("The page image for Qwen OCR could not be opened.") from None


def ask(data, client, sleep):
    """Send the page image with the OCR prompt. Returns (model_name, answer_text)."""
    url, key, model = settings()
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + base64.b64encode(data).decode("ascii")
                }},
            ],
        }],
    }
    # Same retry rule as qwen.py and groq.py: 4 attempts on temporary errors, honouring retry-after.
    for attempt in range(4):
        try:
            response = client.post(url, json=payload, headers={"Authorization": f"Bearer {key}"})
        except httpx.TransportError:
            response = None
        if response is not None and response.status_code not in RETRYABLE:
            break
        delay = 2 ** attempt
        if response is not None:
            try:
                delay = min(float(response.headers.get("retry-after", delay)), 30.0)
            except ValueError:
                pass
        sleep(delay)
    else:
        raise StageError("Qwen OCR is unavailable. Check that Ollama is running, then retry the job.")
    if response.status_code != 200:
        # Only the status code is reported, never the response body, so a key can't leak.
        raise StageError(f"Qwen OCR rejected the request (HTTP {response.status_code}).")
    try:
        body = response.json()
        choice = body["choices"][0]
        content = choice["message"]["content"] or ""
    except (ValueError, KeyError, IndexError, TypeError):
        raise StageError("Qwen OCR returned an unexpected response.") from None
    # A cut-off answer would silently lose the rest of the page, so treat it as a failure.
    if choice.get("finish_reason") == "length":
        raise StageError("Qwen OCR answer was cut off before the end of the page.")
    return body.get("model") or model, content


def parse(content):
    """The JSON object in the answer. Models sometimes wrap it in ``` fences, so take the outer braces."""
    start, end = content.find("{"), content.rfind("}")
    try:
        answer = json.loads(content[start:end + 1]) if start != -1 else None
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise StageError("Qwen OCR did not return the expected JSON.")
    return answer


def to_polygon(bbox, width, height):
    """[x1, y1, x2, y2] on the 0-1000 grid -> Azure-style pixel polygon, or None if unusable."""
    if not isinstance(bbox, list) or len(bbox) != 4:
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in bbox):
        return None
    x1, y1, x2, y2 = (float(v) for v in bbox)
    if not (0 <= x1 < x2 <= GRID and 0 <= y1 < y2 <= GRID):
        return None
    x1, x2 = x1 * width / GRID, x2 * width / GRID
    y1, y2 = y1 * height / GRID, y2 * height / GRID
    # Corners clockwise from top-left, the same order Azure uses.
    return [x1, y1, x2, y1, x2, y2, x1, y2]


def to_azure_shape(answer, width, height):
    """Build the Azure Layout fields that normalize_azure() reads.

    Items with a non-string text or an unusable box are left out and listed in problems,
    so block 6 can report them instead of dropping them silently.
    """
    problems = []
    words = []
    for index, word in enumerate(answer.get("words") or []):
        text = word.get("text") if isinstance(word, dict) else None
        polygon = to_polygon(word.get("bbox_2d"), width, height) if isinstance(word, dict) else None
        if not isinstance(text, str) or polygon is None:
            problems.append(f"qwen word {index}: missing text or unusable box")
            continue
        words.append({"content": text, "polygon": polygon, "confidence": None})

    tables = []
    for t_index, table in enumerate(answer.get("tables") or []):
        cells = []
        raw_cells = table.get("cells") if isinstance(table, dict) else None
        for c_index, cell in enumerate(raw_cells or []):
            if not isinstance(cell, dict):
                problems.append(f"qwen table {t_index} cell {c_index}: not an object")
                continue
            row, column, text = cell.get("row"), cell.get("column"), cell.get("text")
            polygon = to_polygon(cell.get("bbox_2d"), width, height)
            valid_index = all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in (row, column))
            if not valid_index or not isinstance(text, str) or polygon is None:
                problems.append(f"qwen table {t_index} cell {c_index}: missing row, column, text or box")
                continue
            cells.append({
                "rowIndex": row,
                "columnIndex": column,
                "content": text,
                "boundingRegions": [{"pageNumber": 1, "polygon": polygon}],
            })
        tables.append({"cells": cells})

    pages = [{"pageNumber": 1, "width": width, "height": height, "unit": "pixel", "words": words}]
    return {"pages": pages, "tables": tables}, problems


def analyze_image(data, client=None, sleep=time.sleep):
    """Same call as providers.azure.analyze_image: image bytes in, Azure-shaped JSON out.

    Qwen's own answer is kept under "qwenRaw" so the raw OCR evidence is saved with the result.
    """
    settings()  # Fail fast before constructing the HTTP client.
    width, height = image_size(data)
    owns_client = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        model, content = ask(data, client, sleep)
    finally:
        if owns_client:
            client.close()
    analyze, problems = to_azure_shape(parse(content), width, height)
    return {
        "status": "succeeded",
        "analyzeResult": analyze,
        "qwenRaw": {"model": model, "content": content},
        "qwenProblems": problems,
    }