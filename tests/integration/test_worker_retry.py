"""Exercise persisted worker state independently of unimplemented OCR stages."""
import pytest

from inspection_ocr import worker
from inspection_ocr.schemas import ExportArtifact, MappedField, Stage, Verification


def publish(ctx, directory):
    (directory / "out.xlsx").write_bytes((directory / ctx.template.workbook_ref).read_bytes())
    (directory / "audit.json").write_text("{}", encoding="utf-8")
    ctx.exports["xlsx"] = ExportArtifact(format="xlsx", report_ref="out.xlsx", audit_ref="audit.json")


def test_retry_resumes_and_downloads_once(backend, upload_files):
    client, _ = backend
    url = client.post("/jobs", files=upload_files).json()["status_url"]
    job_id = url.split("/")[-1]
    calls = []

    def stage(stage, ctx, directory):
        calls.append(stage)
        if stage == Stage.OCR and calls.count(Stage.OCR) == 1:
            raise RuntimeError("test retry")
        if stage == Stage.EXPORT:
            publish(ctx, directory)

    worker.run_job(job_id, stage)
    assert client.get(url).json()["active_stage"] == "ocr"
    assert client.get(url).json()["status"] == "failed"
    assert client.post(url + "/retry").json()["job_id"] == job_id
    worker.run_job(job_id, stage)
    worker.run_job(job_id, stage)
    assert calls.count(Stage.CLASSIFY) == calls.count(Stage.EXPORT) == 1
    assert calls.count(Stage.OCR) == 2
    status = client.get(url).json()
    assert status["status"] == "completed"
    links = status["downloads"]["xlsx"]
    assert client.get(links["report"]).content == upload_files["workbook"][1]
    assert client.get(links["audit"]).json() == {}


def test_existing_export_survives_interrupted_commit(backend, upload_files, monkeypatch):
    client, _ = backend
    job_id = client.post("/jobs", files=upload_files).json()["job_id"]
    calls = []
    original = worker.transition

    def interrupted(db, job, ctx, status, stage, error=None):
        if status == "completed":
            raise KeyboardInterrupt
        original(db, job, ctx, status, stage, error)

    def stage(stage, ctx, directory):
        if stage == Stage.EXPORT:
            calls.append(stage)
            publish(ctx, directory)

    with monkeypatch.context() as patch:
        patch.setattr(worker, "transition", interrupted)
        with pytest.raises(KeyboardInterrupt):
            worker.run_job(job_id, stage)
    worker.run_job(job_id, stage)
    assert calls == [Stage.EXPORT]
    assert client.get(f"/jobs/{job_id}").json()["status"] == "completed"


def test_review_queue(backend, upload_files):
    client, _ = backend
    url = client.post("/jobs", files=upload_files).json()["status_url"]

    def stage(stage, ctx, directory):
        if stage == Stage.DECIDE:
            ctx.fields["reading"] = MappedField(field_kind="decimal", required=True, mapping_status="missing")
            ctx.fields["unassigned"] = MappedField(field_kind="decimal", required=True, mapping_status="ambiguous")
            ctx.verification["reading"] = Verification(status="needs_review", reason="Missing reading")

    worker.run_job(url.split("/")[-1], stage)
    status = client.get(url).json()
    assert status["status"] == "needs_review"
    fields = client.get(status["review_url"]).json()["fields"]
    assert fields["reading"]["verification"]["reason"] == "Missing reading"
    assert fields["unassigned"]["mapping"]["mapping_status"] == "ambiguous"
