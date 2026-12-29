"""Serve the portal and dispatch durable work independently of incoming requests."""
import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.formparsers import MultiPartException

from .api.jobs import router as jobs_router
from .api.reviews import router as reviews_router
from .config import MAX_REQUEST_BYTES, ROOT
from .queue import dispatch_due

LOG = logging.getLogger(__name__)


async def dispatch_loop(stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(dispatch_due)
        except Exception:
            LOG.exception("Dispatch unavailable; queued work will be retried.")
        try:
            await asyncio.wait_for(stop.wait(), timeout=1)
        except TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app):
    stop = asyncio.Event()
    task = asyncio.create_task(dispatch_loop(stop))
    try:
        yield
    finally:
        stop.set()
        await task


class UploadLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or scope["path"] != "/jobs":
            return await self.app(scope, receive, send)
        headers = dict(scope["headers"])
        message = "Upload exceeds the total request size limit."
        length = headers.get(b"content-length", b"0")
        if length.isdigit() and int(length) > MAX_REQUEST_BYTES:
            return await JSONResponse({"detail": message}, status_code=413)(scope, receive, send)
        received = 0

        async def limited_receive():
            nonlocal received
            event = await receive()
            received += len(event.get("body", b""))
            if received > MAX_REQUEST_BYTES:
                # The multipart parser closes its temporary files on this exception.
                raise MultiPartException(message)
            return event

        async def limited_send(event):
            if event["type"] == "http.response.start" and received > MAX_REQUEST_BYTES:
                event = {**event, "status": 413}
            await send(event)

        await self.app(scope, limited_receive, limited_send)


app = FastAPI(title="Inspection OCR", lifespan=lifespan)
app.add_middleware(UploadLimit)
app.include_router(jobs_router)
app.include_router(reviews_router)
app.mount("/", StaticFiles(directory=ROOT / "frontend", html=True), name="portal")
