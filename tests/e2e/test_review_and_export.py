"""Exercise native OCR mapping, real review/rules and export with controlled vision responses."""
from io import BytesIO

import pymupdf
from openpyxl import load_workbook

from inspection_ocr import worker
from inspection_ocr.schemas import Stage
from inspection_ocr.pipeline import verify_vision, fallback


def ruled_report():
    with pymupdf.open() as document:
        page = document.new_page(width=500, height=300)
        xs = (20, 100, 180, 260, 340, 420)
        for x in xs:
            page.draw_line((x, 40), (x, 120))
        for y in (40, 80, 120):
            page.draw_line((20, y), (420, y))
        for r, row in enumerate((("Item", "B no", "1", "2", "3"), ("7", "32", "104.35", "104.40", "104.50"))):
            for x, value in zip(xs, row):
                page.insert_text((x + 8, 65 + r * 40), value)
        return document.tobytes()


def test_upload_review_and_real_export(backend, upload_files):
    client, directory = backend
    upload_files["report"] = ("ruled.pdf", ruled_report())
    result = client.post("/jobs", files=upload_files)
    assert result.status_code == 202
    job_id = result.json()["job_id"]
    url = f"/jobs/{job_id}"

    def stage(stage, ctx, path):
        if stage == Stage.VERIFY_VISION:
            verify_vision.run(ctx, path, read=lambda *_: (
                "test", '{"field_id":"item-7-sample-1","state":"read","text":"104.80"}'))
        elif stage == Stage.FALLBACK:
            fallback.run(ctx, path, read=lambda *_: (
                "test", '{"field_id":"item-7-sample-1","state":"read","text":"104.35"}'))
        else:
            worker.execute_stage(stage, ctx, path)

    worker.run_job(job_id, stage)
    status = client.get(url).json()
    assert status["status"] == "needs_review", status
    queue = client.get(url + "/review").json()
    item = queue["fields"]["item-7-sample-1"]
    assert item["verification"]["reason"] == "ocr_and_vision_disagree", item
    assert item["candidate"]["raw_text"] == "104.35"
    assert client.get(item["crop_url"]).status_code == 200
    assert client.get(url + "/artifacts/xlsx/report").status_code == 404
    response = client.post(url + "/review", json={
        "expected_revision": queue["revision"], "reviewer_id": "test-reviewer",
        "decisions": {"item-7-sample-1": {"status": "corrected", "value": "104.35", "reason": "source checked"}},
    })
    assert response.status_code == 200, response.text
    worker.run_job(job_id, stage)
    status = client.get(url).json()
    assert status["status"] == "completed", status
    links = status["downloads"]["xlsx"]
    report = client.get(links["report"])
    assert report.status_code == 200
    assert load_workbook(BytesIO(report.content))["Inspection"]["J15"].value == 104.35
    audit = client.get(links["audit"]).json()
    field = audit["fields"]["item-7-sample-1"]
    assert field["review_decision"]["reviewer_id"] == "test-reviewer"
    assert field["rule_result"]["status"] == "in_tolerance"
    assert (directory / job_id / "workbook.xlsx").read_bytes() == upload_files["workbook"][1]


def test_google_request_is_rejected_at_intake(backend, upload_files):
    client, _ = backend
    assert client.post("/jobs", files=upload_files, data={"requested_exports":"google_sheets"}).status_code == 422


def test_matching_native_and_vision_complete_without_human_review(backend, upload_files):
    client, _ = backend
    upload_files["report"] = ("ruled.pdf", ruled_report())
    job_id = client.post("/jobs", files=upload_files).json()["job_id"]

    def stage(stage, ctx, path):
        if stage == Stage.VERIFY_VISION:
            verify_vision.run(ctx, path, read=lambda *_: (
                "test", '{"field_id":"item-7-sample-1","state":"read","text":"104.35"}'))
        else:
            worker.execute_stage(stage, ctx, path)

    worker.run_job(job_id, stage)
    status = client.get(f"/jobs/{job_id}").json()
    assert status["status"] == "completed", status
    audit = client.get(status["downloads"]["xlsx"]["audit"]).json()
    assert audit["fields"]["item-7-sample-1"]["source"] == "automated_verification"


def test_scanned_report_qwen_path_to_export(backend, upload_files, monkeypatch):
    import json

    import httpx

    from inspection_ocr.pipeline import ocr
    from inspection_ocr.providers import qwen_ocr

    client, _ = backend
    with pymupdf.open(stream=ruled_report(), filetype="pdf") as pdf:
        upload_files["report"] = ("scan.png", pdf[0].get_pixmap().tobytes("png"))
    monkeypatch.setenv("OCR_PROVIDER", "qwen")
    monkeypatch.setenv("QWEN_OCR_MODEL", "test-qwen")
    # Fake Ollama response has the same structure as the adapter's real contract.
    cells = [
        {"row": r, "column": c, "text": text,
         "bbox_2d": [40 + c * 160, 133 + r * 133, 200 + c * 160, 266 + r * 133]}
        for r, row in enumerate((("Item", "B no", "1", "2", "3"), ("7", "32", "104.35", "104.40", "104.50")))
        for c, text in enumerate(row)
    ]
    response = {"model": "test-qwen", "choices": [{"finish_reason": "stop", "message": {
        "content": json.dumps({"words": [], "tables": [{"cells": cells}]})}}]}
    job_id = client.post("/jobs", files=upload_files).json()["job_id"]

    def stage(stage, ctx, path):
        if stage == Stage.OCR:
            with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))) as model:
                ocr.run(ctx, path, analyze=lambda data: qwen_ocr.analyze_image(data, client=model))
        elif stage == Stage.VERIFY_VISION:
            verify_vision.run(ctx, path, read=lambda *_: (
                "test", '{"field_id":"item-7-sample-1","state":"read","text":"104.35"}'))
        else:
            worker.execute_stage(stage, ctx, path)

    worker.run_job(job_id, stage)
    status = client.get(f"/jobs/{job_id}").json()
    assert status["status"] == "completed", status
    audit = client.get(status["downloads"]["xlsx"]["audit"]).json()
    assert audit["raw_ocr_refs"]["1"][0].startswith("ocr/p1-qwen-")
    assert audit["fields"]["item-7-sample-1"]["candidate"]["source"] == "ocr"
