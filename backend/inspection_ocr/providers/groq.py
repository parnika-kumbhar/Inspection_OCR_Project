"""Call the configured Groq-hosted vision model."""
import base64
import os
import time

import httpx

from ..pipeline import StageError

URL = "https://api.groq.com/openai/v1/chat/completions"
TIMEOUT = httpx.Timeout(60.0)
RETRYABLE = {408, 429, 500, 502, 503, 504}


def settings():
    key = os.getenv("GROQ_API_KEY")
    model = os.getenv("GROQ_MODEL")
    if not key or not model:
        raise StageError("Groq vision is not configured. Set GROQ_API_KEY and GROQ_MODEL.")
    return key, model


def read_image(png, prompt, client=None, sleep=time.sleep):
    """Send one image with one prompt. Returns (model_name, answer_text)."""
    key, model = settings()
    payload = {
        "model": model,
        "temperature": 0,
        "max_tokens": 1024,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {
                    "url": "data:image/png;base64," + base64.b64encode(png).decode("ascii")
                }},
            ],
        }],
    }
    owns_client = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        for attempt in range(4):
            try:
                response = client.post(URL, json=payload, headers={"Authorization": f"Bearer {key}"})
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
            raise StageError("Groq vision is temporarily unavailable. Try the job again later.")
    finally:
        if owns_client:
            client.close()
    if response.status_code != 200:
        raise StageError(f"Groq vision rejected the request (HTTP {response.status_code}).")
    try:
        body = response.json()
        content = body["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise StageError("Groq vision returned an unexpected response.") from None
    return body.get("model") or model, content or ""