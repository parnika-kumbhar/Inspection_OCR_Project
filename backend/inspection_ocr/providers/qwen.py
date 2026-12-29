"""Send unresolved source crops to the configured Qwen vision model, served locally by Ollama."""
import base64
import os
import time

import httpx

from ..pipeline import StageError

# Ollama's OpenAI-compatible endpoint on the same machine.
# Inside Docker, set QWEN_URL=http://host.docker.internal:11434/v1/chat/completions instead.
DEFAULT_URL = "http://localhost:11434/v1/chat/completions"
# A local 4B model on a CPU is slower than a hosted API, so allow more time than Groq's 60 s.
TIMEOUT = httpx.Timeout(120.0)
RETRYABLE = {408, 429, 500, 502, 503, 504}


def settings():
    # Credentials and addresses come from the runtime environment (README rule).
    url = os.getenv("QWEN_URL") or DEFAULT_URL
    # Ollama ignores the key, but the OpenAI-style header still needs a value.
    key = os.getenv("QWEN_API_KEY") or "ollama"
    model = os.getenv("QWEN_MODEL")
    if not model:
        raise StageError("Qwen fallback is not configured. Set QWEN_MODEL to the Ollama model name.")
    return url, key, model


def read_image(png, prompt, client=None, sleep=time.sleep):
    """Send one image with one prompt. Returns (model_name, answer_text)."""
    url, key, model = settings()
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
        # Same retry rule as Groq: 4 attempts on temporary errors, honouring retry-after.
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
            raise StageError("Qwen fallback is unavailable. Check that Ollama is running, then retry the job.")
    finally:
        if owns_client:
            client.close()
    if response.status_code != 200:
        # Only the status code is reported, never the response body, so a key can't leak.
        raise StageError(f"Qwen fallback rejected the request (HTTP {response.status_code}).")
    try:
        body = response.json()
        content = body["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise StageError("Qwen fallback returned an unexpected response.") from None
    return body.get("model") or model, content or ""