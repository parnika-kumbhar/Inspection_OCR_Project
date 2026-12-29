"""List unresolved fields, serve cell evidence, and accept reviewer decisions."""
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ..config import ARTIFACT_ROOT
from ..db import session
from ..repository import pending_review, transition
from ..schemas import Ref, ReviewDecision, Stage, WorkflowContext
from ..storage import artifact_path
from .jobs import find_job

router = APIRouter()


class ReviewDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["confirmed", "corrected", "confirmed_blank", "unresolved"]
    value: str | None = None
    reason: Ref


class ReviewSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=0)
    # Temporary caller-supplied identifier until OIDC login (auth.py) is implemented.
    reviewer_id: Ref
    decisions: dict[Ref, ReviewDecisionInput] = Field(min_length=1)


def find_crop_ref(ctx, directory, field_id):
    """Return the first existing job-relative crop reference for a field."""
    field = ctx.fields.get(field_id)
    if field is None:
        return None
    candidates = []
    if vision := ctx.vision_readings.get(field_id):
        candidates.append(vision.crop_ref)
    if fallback := ctx.fallback_readings.get(field_id):
        candidates.append(fallback.crop_ref)
    if field.candidate_id and (cand := ctx.candidates.get(field.candidate_id)):
        candidates.append(cand.evidence.crop_ref)
    if field.evidence:
        candidates.append(field.evidence.crop_ref)
    for ref in candidates:
        if ref and artifact_path(directory, ref) is not None:
            return ref
    return None


def find_page_url(ctx, job_id, field):
    """Return the original rendered page URL when Block 5 saved one."""
    page_number = field.evidence.page_number if field.evidence else None
    if page_number is None and field.candidate_id and (cand := ctx.candidates.get(field.candidate_id)):
        page_number = cand.evidence.page_number
    if page_number is not None and page_number in ctx.images:
        return f"/jobs/{job_id}/preprocessing/{page_number}/original.png"
    return None


def serialize_review_fields(ctx, job_id, directory, pending):
    """Attach OCR, vision, fallback, rule and evidence links to pending fields."""
    fields = {}
    for field_id, entry in pending.items():
        field = entry["mapping"]
        candidate = ctx.candidates.get(field.candidate_id) if field.candidate_id else None
        vision = ctx.vision_readings.get(field_id)
        fallback = ctx.fallback_readings.get(field_id)
        decision = ctx.review_decisions.get(field_id)
        rule = ctx.rule_results.get(field_id)
        crop_ref = find_crop_ref(ctx, directory, field_id)
        fields[field_id] = {
            "mapping": field.model_dump(mode="json"),
            "verification": entry["verification"].model_dump(mode="json") if entry["verification"] else None,
            "candidate": candidate.model_dump(mode="json") if candidate else None,
            "vision_reading": vision.model_dump(mode="json") if vision else None,
            "fallback_reading": fallback.model_dump(mode="json") if fallback else None,
            "decision": decision.model_dump(mode="json") if decision else None,
            "rule_result": rule.model_dump(mode="json") if rule else None,
            "crop_url": f"/jobs/{job_id}/review/{quote(field_id, safe='')}/crop" if crop_ref else None,
            "page_url": find_page_url(ctx, job_id, field),
        }
    return fields


@router.get("/jobs/{job_id}/review")
def review_queue(job_id: UUID):
    with session() as db:
        job = find_job(db, job_id)
        if job.status != "needs_review":
            raise HTTPException(409, "This job is not awaiting review.")
        ctx = WorkflowContext.model_validate(job.context)
        directory = ARTIFACT_ROOT / job.id
        pending = pending_review(ctx)
        return {
            "job_id": job.id,
            "revision": ctx.revision,
            "status": job.status,
            "active_stage": job.stage,
            "part_number": ctx.part_number,
            "template_id": ctx.template.template_id,
            "template_revision": ctx.template.revision,
            "fields": serialize_review_fields(ctx, job.id, directory, pending),
        }


@router.get("/jobs/{job_id}/review/{field_id}/crop")
def review_crop(job_id: UUID, field_id: str):
    with session() as db:
        job = find_job(db, job_id)
        ctx = WorkflowContext.model_validate(job.context)
        if field_id not in ctx.fields:
            raise HTTPException(404, "Field not found.")
        directory = ARTIFACT_ROOT / job.id
        ref = find_crop_ref(ctx, directory, field_id)
        path = artifact_path(directory, ref)
        if path is None:
            raise HTTPException(404, "Crop image is unavailable.")
        return FileResponse(path, media_type="image/png")


@router.post("/jobs/{job_id}/review")
def submit_review(job_id: UUID, submission: ReviewSubmission):
    with session() as db, db.begin():
        job = find_job(db, job_id, lock=True)
        if job.status != "needs_review":
            raise HTTPException(409, "This job is not awaiting review.")
        ctx = WorkflowContext.model_validate(job.context)
        if ctx.revision != submission.expected_revision:
            raise HTTPException(
                409,
                detail={
                    "message": "This job was updated by another reviewer. Refresh before saving.",
                    "current_revision": ctx.revision,
                },
            )

        pending = pending_review(ctx)
        now = datetime.now(UTC)
        for field_id, item in submission.decisions.items():
            if field_id not in ctx.fields:
                raise HTTPException(422, detail=f"Unknown field: {field_id}")
            if field_id not in pending:
                raise HTTPException(409, detail=f"Field {field_id} is not awaiting review.")
            try:
                value = item.value.strip() if item.status in {"confirmed", "corrected"} and item.value is not None else item.value
                decision = ReviewDecision(
                    status=item.status,
                    value=value,
                    reviewer_id=submission.reviewer_id,
                    decided_at=now,
                    reason=item.reason,
                )
            except ValidationError as exc:
                errors = [
                    {"loc": ["body", "decisions", field_id, *err["loc"]], "msg": err["msg"], "type": err["type"]}
                    for err in exc.errors()
                ]
                raise HTTPException(422, detail=errors) from exc
            ctx.review_decisions[field_id] = decision
            # Clear stale Block 12 results so the updated reading is re-checked cleanly.
            ctx.rule_results.pop(field_id, None)

        remaining = pending_review(ctx)
        directory = ARTIFACT_ROOT / job.id
        if remaining:
            transition(db, job, ctx, "needs_review", Stage.REVIEW)
            return {
                "job_id": job.id,
                "revision": ctx.revision,
                "status": "needs_review",
                "active_stage": Stage.REVIEW.value,
                "remaining_count": len(remaining),
                "fields": serialize_review_fields(ctx, job.id, directory, remaining),
            }

        transition(db, job, ctx, "queued", Stage.VALIDATE_RULES)
        return {
            "job_id": job.id,
            "revision": ctx.revision,
            "status": "queued",
            "active_stage": Stage.VALIDATE_RULES.value,
            "remaining_count": 0,
            "fields": {},
        }
