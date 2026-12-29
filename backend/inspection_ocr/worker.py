"""Advance one locked, durable checkpoint at a time."""
import importlib
import logging
from urllib.parse import urlparse

from sqlalchemy import select

from .config import ARTIFACT_ROOT
from .db import session
from .models import Job
from .pipeline import StageError
from .repository import pending_review, transition
from .schemas import Stage, WorkflowContext
from .storage import artifact_path

LOG = logging.getLogger(__name__)
STAGES = list(Stage)


class StageUnavailable(StageError):
    pass


def execute_stage(stage, ctx, directory):
    module = importlib.import_module(f".pipeline.{stage.value}", package=__package__)
    run = getattr(module, "run", None)
    if run is None:
        raise StageUnavailable(f"The {stage.value} stage has not been implemented.")
    run(ctx, directory)


def report_available(directory, artifact):
    if artifact.format == "google_sheets":
        url = urlparse(artifact.report_ref)
        return url.scheme == "https" and url.netloc == "docs.google.com" and url.path.startswith("/spreadsheets/d/")
    return artifact_path(directory, artifact.report_ref) is not None


def exports_ready(ctx, directory):
    return all(
        (artifact := ctx.exports.get(fmt)) is not None
        and report_available(directory, artifact)
        and artifact_path(directory, artifact.audit_ref) is not None
        for fmt in ctx.requested_exports
    )


def advance(db, job, run):
    ctx = WorkflowContext.model_validate(job.context)
    stage = Stage(job.stage)
    if job.status == "queued":
        transition(db, job, ctx, "processing", stage)
        return
    directory = ARTIFACT_ROOT / job.id
    try:
        if stage == Stage.REVIEW:
            if pending_review(ctx):
                transition(db, job, ctx, "needs_review", stage)
                return
        elif stage == Stage.EXPORT:
            # A completed export checkpoint survives a crash before the DB commit.
            receipt = directory / "export-checkpoint.json"
            if receipt.is_file():
                saved = WorkflowContext.model_validate_json(receipt.read_bytes())
                if saved.job_id == ctx.job_id and saved.revision == ctx.revision:
                    ctx.exports = saved.exports
            if not exports_ready(ctx, directory):
                run(stage, ctx, directory)
                if not exports_ready(ctx, directory):
                    raise StageUnavailable("Export did not produce the requested report and audit.")
                temporary = directory / "export-checkpoint.tmp"
                temporary.write_text(ctx.model_dump_json(), encoding="utf-8")
                temporary.replace(receipt)
            transition(db, job, ctx, "completed", stage)
            return
        else:
            run(stage, ctx, directory)
        if ctx.status == "needs_review":
            transition(db, job, ctx, "needs_review", Stage.REVIEW)
        elif stage == Stage.CLASSIFY and ctx.pages and not any(
            region.route == "native_text" for page in ctx.pages.values() for region in page.regions
        ):
            transition(db, job, ctx, "processing", Stage.PREPROCESS)
        elif stage == Stage.EXTRACT_TEXT and ctx.native_extraction and not ctx.native_extraction.ocr_fallbacks and not any(
            region.route == "ocr" for page in ctx.pages.values() for region in page.regions
        ):
            transition(db, job, ctx, "processing", Stage.MAP_FIELDS)
        else:
            transition(db, job, ctx, "processing", STAGES[STAGES.index(stage) + 1])
    except Exception as exc:
        LOG.exception("Job %s failed at %s", job.id, stage.value)
        prior = WorkflowContext.model_validate(job.context)
        message = str(exc) if isinstance(exc, StageError) else f"The {stage.value} stage failed. See worker logs."
        transition(db, job, prior, "failed", stage, message)


def run_job(job_id, run=execute_stage):
    while True:
        with session() as db, db.begin():
            job = db.scalar(select(Job).where(Job.id == job_id).with_for_update())
            if job is None or job.status not in {"queued", "processing"}:
                return
            advance(db, job, run)
