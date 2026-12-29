"""Submit and poll Azure Document Intelligence OCR requests."""
import os
import time

import httpx

from ..pipeline import StageError

API_VERSION = os.getenv("AZURE_API_VERSION") or "2024-11-30"
TIMEOUT = httpx.Timeout(30.0)
POLL_SECONDS = 2.0
MAX_WAIT_SECONDS = 180
RETRYABLE = {408, 429, 500, 502, 503, 504}


def settings():
    endpoint = (os.getenv("AZURE_ENDPOINT") or "").rstrip("/")
    key = os.getenv("AZURE_KEY")
    if not endpoint or not key:
        raise StageError("Azure OCR is not configured. Set AZURE_ENDPOINT and AZURE_KEY.")
    return endpoint, key


def send(client, method, url, sleep, **kwargs):
    """Send a request, retrying temporary failures with a growing pause."""
    for attempt in range(4):
        try:
            response = client.request(method, url, **kwargs)
        except httpx.TransportError:
            response = None
        if response is not None and response.status_code not in RETRYABLE:
            return response
        sleep(2 ** attempt)
    raise StageError("Azure OCR is temporarily unavailable. Try the job again later.")


def analyze_image(data, client=None, sleep=time.sleep):
    """Send image bytes to the layout model and return the finished JSON result."""
    endpoint, key = settings()
    headers = {"Ocp-Apim-Subscription-Key": key}
    owns_client = client is None
    client = client or httpx.Client(timeout=TIMEOUT)
    try:
        submit = send(
            client, "POST",
            f"{endpoint}/documentintelligence/documentModels/prebuilt-layout:analyze",
            sleep,
            params={"api-version": API_VERSION},
            headers={**headers, "Content-Type": "application/octet-stream"},
            content=data,
        )
        poll_url = submit.headers.get("Operation-Location", "")
        if submit.status_code != 202 or not poll_url.startswith(endpoint + "/"):
            raise StageError(f"Azure OCR rejected the request (HTTP {submit.status_code}).")
        waited = 0.0
        while waited <= MAX_WAIT_SECONDS:
            reply = send(client, "GET", poll_url, sleep, headers=headers)
            if reply.status_code != 200:
                raise StageError(f"Azure OCR status check failed (HTTP {reply.status_code}).")
            body = reply.json()
            status = body.get("status")
            if status == "succeeded":
                return body
            if status == "failed":
                raise StageError("Azure OCR could not read the page.")
            sleep(POLL_SECONDS)
            waited += POLL_SECONDS
        raise StageError("Azure OCR took too long. Try the job again.")
    finally:
        if owns_client:
            client.close()