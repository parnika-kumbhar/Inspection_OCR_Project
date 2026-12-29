"""Multipart intake, durable job status, retries and published artifacts."""
import shutil
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from ..config import ARTIFACT_ROOT, MAX_FILE_BYTES
from ..db import session
from ..models import Job
from ..repository import transition
from ..schemas import Candidate, ExportFormat, Stage, TemplateSelection, WorkflowContext
from ..storage import artifact_path, save_upload, validate_report
from ..templates import registered_templates, snapshot_template
from ..worker import report_available

router = APIRouter()


@router.get("/template-profiles")
def list_templates():
    return [
        {"template_id": key[0], "revision": key[1], "workbook_filename": files[1].name}
        for key, files in registered_templates().items()
    ]


@router.post("/jobs", status_code=202)
def create_job(
    report: Annotated[UploadFile, File()],
    workbook: Annotated[UploadFile | None, File()] = None,
    profile: Annotated[UploadFile | None, File()] = None,
    template_id: Annotated[str | None, Form(max_length=256)] = None,
    revision: Annotated[str | None, Form(max_length=256)] = None,
    part_number: Annotated[str | None, Form(max_length=256)] = None,
    requested_exports: Annotated[list[ExportFormat] | None, Form()] = None,
):
    if requested_exports and any(fmt != "xlsx" for fmt in requested_exports):
        raise HTTPException(422, detail=[{"loc": ["body", "requested_exports"],
                                         "msg": "Google Sheets is not enabled; choose Excel."}])
    part_number = (part_number or "").strip() or None
    revision = (revision or "").strip() or None
    job_id = uuid4()
    directory = ARTIFACT_ROOT / str(job_id)
    directory.mkdir(parents=True, mode=0o700)
    try:
        source = save_upload(report, directory, "report", [".pdf", ".png", ".jpg", ".jpeg"], MAX_FILE_BYTES)
        validate_report(source)
        mapping = snapshot_template(directory, workbook, profile, template_id, revision, part_number)
        ctx = WorkflowContext(
            job_id=job_id, source_ref=source.name, part_number=part_number or mapping.get("part_number"),
            template=TemplateSelection(template_id=mapping["template_id"], revision=mapping["revision"],
                                       workbook_ref="workbook.xlsx", profile_ref="profile.json"),
            requested_exports=list(dict.fromkeys(requested_exports or ["xlsx"])),
        )
        with session() as db, db.begin():
            job = Job(id=str(job_id))
            db.add(job)
            transition(db, job, ctx, "queued", Stage.CLASSIFY)
    except DBAPIError as exc:
        # A lost commit acknowledgement can still mean the job was accepted.
        if not exc.connection_invalidated:
            shutil.rmtree(directory)
        raise
    except Exception:
        shutil.rmtree(directory)
        raise
    return {"job_id": job_id, "status": "queued", "status_url": f"/jobs/{job_id}"}


def find_job(db, job_id, *, lock=False):
    query = select(Job).where(Job.id == str(job_id))
    job = db.scalar(query.with_for_update() if lock else query)
    if job is None:
        raise HTTPException(404, "Job not found.")
    return job


@router.get("/jobs/{job_id}")
def job_status(job_id: UUID):
    with session() as db:
        job = find_job(db, job_id)
        result = {"job_id": job.id, "status": job.status, "active_stage": job.stage, "error": job.error}
        if job.context.get("pages"):
            result["page_plan_url"] = f"/jobs/{job_id}/pages"
        if job.context.get("native_extraction") is not None:
            result["native_text_url"] = f"/jobs/{job_id}/native-text"
        if job.context.get("images"):
            result["preprocessing_url"] = f"/jobs/{job_id}/preprocessing"
        if job.status == "needs_review":
            result["review_url"] = f"/jobs/{job_id}/review"
            result["review_page_url"] = f"/review.html?job_id={job_id}"
        if job.context.get("rule_results"):
            result["rules_url"] = f"/jobs/{job_id}/rules"
        if job.status == "completed":
            result["downloads"] = {
                fmt: {kind: f"/jobs/{job_id}/artifacts/{fmt}/{kind}" for kind in ("report", "audit")}
                for fmt in job.context["exports"]
            }
        return result


@router.get("/jobs/{job_id}/pages")
def page_plan(job_id: UUID):
    with session() as db:
        job = find_job(db, job_id)
        pages = job.context.get("pages", {})
        if not pages:
            raise HTTPException(409, "Page classification is not available yet.")
        return {"job_id": job.id, "pages": [pages[key] for key in sorted(pages, key=int)]}


@router.get("/jobs/{job_id}/native-text")
def native_text(job_id: UUID):
    with session() as db:
        job = find_job(db, job_id)
        extraction = job.context.get("native_extraction")
        if extraction is None:
            raise HTTPException(409, "Native text extraction is not available for this job.")
        groups = {"field_values": {}, "table_cells": {}, "tokens": {}}
        names = {"field_value": "field_values", "table_cell": "table_cells", "token": "tokens"}
        for key, record in job.context["candidates"].items():
            if record["source"] == "native_text" and record.get("kind") in names:
                groups[names[record["kind"]]][key] = Candidate.model_validate(record).model_dump(exclude_defaults=True)
        return {"job_id": job.id, **extraction, **groups}


def image_assets(image):
    assets = {"original.png": image["original_ref"], "processed.png": image.get("processed_ref"),
              "transform.json": image.get("transform_ref")}
    for index, crop in enumerate(image.get("crops", []), 1):
        for variant in ("original", "processed"):
            assets[f"crop-{index}-{variant}.png"] = crop.get(variant + "_ref")
    return {name: ref for name, ref in assets.items() if ref}


@router.get("/jobs/{job_id}/preprocessing")
def preprocessing(job_id: UUID):
    with session() as db:
        job = find_job(db, job_id)
        images = job.context.get("images", {})
        if not images:
            raise HTTPException(409, "Preprocessed pages are not available for this job.")
        pages = []
        for number in sorted(images, key=int):
            image = images[number]
            base = f"/jobs/{job_id}/preprocessing/{number}/"
            page = {"page_number": int(number), "alignment": image["alignment"],
                    "reason": image.get("alignment_reason"), "unresolved_fields": image.get("unresolved_fields", {}),
                    "original_url": base + "original.png", "crops": []}
            if image.get("processed_ref"):
                page["processed_url"] = base + "processed.png"
            if image.get("transform_ref"):
                page["transform_url"] = base + "transform.json"
            for index, crop in enumerate(image.get("crops", []), 1):
                item = {k: v for k, v in crop.items() if not k.endswith("_ref") and v is not None}
                for variant in ("original", "processed"):
                    if crop.get(variant + "_ref"):
                        item[variant + "_url"] = f"{base}crop-{index}-{variant}.png"
                page["crops"].append(item)
            pages.append(page)
        return {"job_id": job_id, "pages": pages}


@router.get("/jobs/{job_id}/preprocessing/{page_number}/{asset}")
def preprocessing_asset(job_id: UUID, page_number: int, asset: str):
    with session() as db:
        job = find_job(db, job_id)
        image = job.context.get("images", {}).get(str(page_number))
        ref = image_assets(image).get(asset) if image else None
        path = artifact_path(ARTIFACT_ROOT / job.id, ref)
        if path is None:
            raise HTTPException(404, "Preprocessing artifact is unavailable.")
        return FileResponse(path, media_type="application/json" if asset == "transform.json" else "image/png")


@router.post("/jobs/{job_id}/retry", status_code=202)
def retry(job_id: UUID):
    with session() as db, db.begin():
        job = find_job(db, job_id, lock=True)
        if job.status != "failed":
            raise HTTPException(409, "Only failed jobs can be retried.")
        transition(db, job, WorkflowContext.model_validate(job.context), "queued", Stage(job.stage))
    return {"job_id": job_id, "status": "queued"}


@router.get("/jobs/{job_id}/rules")
def rule_results(job_id: UUID):
    with session() as db:
        job = find_job(db, job_id)
        rules = job.context.get("rule_results", {})
        if not rules:
            raise HTTPException(409, "Rule validation results are not available yet.")
        return {"job_id": job.id, "rules": rules}


@router.get("/jobs/{job_id}/artifacts/{fmt}/{kind}")
def download(job_id: UUID, fmt: ExportFormat, kind: Literal["report", "audit"]):
    with session() as db:
        job = find_job(db, job_id)
        ctx = WorkflowContext.model_validate(job.context)
        artifact = ctx.exports.get(fmt)
        directory = ARTIFACT_ROOT / job.id
        if job.status != "completed" or artifact is None:
            raise HTTPException(404, "Artifact is unavailable.")
        if fmt == "google_sheets" and kind == "report" and report_available(directory, artifact):
            return RedirectResponse(artifact.report_ref)
        path = artifact_path(directory, artifact.audit_ref if kind == "audit" else artifact.report_ref)
        if path is None:
            raise HTTPException(404, "Artifact is unavailable.")
        return FileResponse(path, filename=path.name)
