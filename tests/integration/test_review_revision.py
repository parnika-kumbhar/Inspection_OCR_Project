"""Integration tests for Block 11 human review API, revisions, and Block 12 handoff."""
from io import BytesIO

from PIL import Image

from inspection_ocr import worker
from inspection_ocr.schemas import (
    BoundingBox,
    Candidate,
    Evidence,
    ExportArtifact,
    MappedField,
    Stage,
    Verification,
    VisionReading,
)


def make_png():
    buffer = BytesIO()
    Image.new("RGB", (20, 12), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def publish(ctx, directory):
    (directory / "out.xlsx").write_bytes((directory / ctx.template.workbook_ref).read_bytes())
    (directory / "audit.json").write_text("{}", encoding="utf-8")
    ctx.exports["xlsx"] = ExportArtifact(format="xlsx", report_ref="out.xlsx", audit_ref="audit.json")


def pause_for_review(job_id):
    def stage(stage, ctx, directory):
        if stage == Stage.MAP_FIELDS:
            crop = directory / "vision" / "item-7-sample-1.png"
            crop.parent.mkdir(parents=True, exist_ok=True)
            crop.write_bytes(make_png())
            box = BoundingBox(x0=0.1, y0=0.2, x1=0.3, y1=0.4)
            evidence = Evidence(page_number=1, box=box, crop_ref="vision/item-7-sample-1.png")
            ctx.candidates["cand-1"] = Candidate(
                raw_text="10480", source="ocr", confidence=0.91, evidence=evidence,
            )
            ctx.fields["item-7-sample-1"] = MappedField(
                field_kind="decimal", item_id="7", drawing_number="32", sample_index=1,
                required=True, worksheet="Inspection", cell="J15",
                candidate_id="cand-1", evidence=evidence, mapping_status="mapped",
            )
            ctx.fields["extra-note"] = MappedField(
                field_kind="text", item_id="8", sample_index=1,
                required=False, worksheet="Inspection", cell="K15", mapping_status="missing",
            )
            ctx.vision_readings["item-7-sample-1"] = VisionReading(
                provider="groq", model="test-groq", state="read",
                raw_text="104.80", crop_ref="vision/item-7-sample-1.png",
            )
            ctx.fallback_readings["item-7-sample-1"] = VisionReading(
                provider="qwen", model="test-qwen", state="read",
                raw_text="104.35", crop_ref="vision/item-7-sample-1.png",
            )
        elif stage == Stage.DECIDE:
            ctx.verification["item-7-sample-1"] = Verification(
                status="needs_review", reason="ocr_and_vision_disagree",
            )
            ctx.verification["extra-note"] = Verification(
                status="needs_review", reason="mapping_missing",
            )
        elif stage == Stage.EXPORT:
            publish(ctx, directory)

    worker.run_job(job_id, stage)
    return stage


def test_review_queue_serves_evidence_crop_and_rejects_stale_revision(backend, upload_files):
    client, _ = backend
    job_id = client.post("/jobs", files=upload_files).json()["job_id"]
    pause_for_review(job_id)

    status = client.get(f"/jobs/{job_id}").json()
    assert status["status"] == "needs_review"
    assert status["review_page_url"] == f"/review.html?job_id={job_id}"
    assert client.get("/review.html").status_code == 200

    queue = client.get(status["review_url"]).json()
    item = queue["fields"]["item-7-sample-1"]
    assert item["candidate"]["raw_text"] == "10480"
    assert item["vision_reading"]["raw_text"] == "104.80"
    assert item["fallback_reading"]["raw_text"] == "104.35"
    assert item["crop_url"] is not None
    crop = client.get(item["crop_url"])
    assert crop.status_code == 200
    assert crop.headers["content-type"] == "image/png"
    assert client.get(f"/jobs/{job_id}/review/missing-field/crop").status_code == 404

    old_revision = queue["revision"]
    # First reviewer saves one of the two pending fields.
    first = client.post(
        status["review_url"],
        json={
            "expected_revision": old_revision,
            "reviewer_id": "alice",
            "decisions": {
                "extra-note": {"status": "confirmed_blank", "value": None, "reason": "Empty cell"},
            },
        },
    )
    assert first.status_code == 200
    assert first.json()["status"] == "needs_review"
    assert first.json()["remaining_count"] == 1
    assert first.json()["revision"] == old_revision + 1

    # Second reviewer tries to save using the stale revision -> 409 Conflict.
    stale = client.post(
        status["review_url"],
        json={
            "expected_revision": old_revision,
            "reviewer_id": "bob",
            "decisions": {
                "item-7-sample-1": {"status": "confirmed", "value": "104.80", "reason": "Bob reading"},
            },
        },
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["current_revision"] == first.json()["revision"]

    # Already-resolved field returns 409; unknown field returns 422; invalid blank value returns 422.
    current_rev = first.json()["revision"]
    assert client.post(
        status["review_url"],
        json={
            "expected_revision": current_rev,
            "reviewer_id": "bob",
            "decisions": {"extra-note": {"status": "confirmed_blank", "value": None, "reason": "Repeat"}},
        },
    ).status_code == 409
    assert client.post(
        status["review_url"],
        json={
            "expected_revision": current_rev,
            "reviewer_id": "bob",
            "decisions": {"no-such-field": {"status": "confirmed", "value": "1", "reason": "Bad"}},
        },
    ).status_code == 422
    assert client.post(
        status["review_url"],
        json={
            "expected_revision": current_rev,
            "reviewer_id": "bob",
            "decisions": {"item-7-sample-1": {"status": "confirmed_blank", "value": "104", "reason": "Bad"}},
        },
    ).status_code == 422


def test_review_hands_off_to_block_12_and_loops_back_on_invalid_decimal(backend, upload_files):
    client, _ = backend
    job_id = client.post("/jobs", files=upload_files).json()["job_id"]
    pause_for_review(job_id)

    def run_real_rules(stage, ctx, directory):
        if stage == Stage.VALIDATE_RULES:
            worker.execute_stage(stage, ctx, directory)
        elif stage == Stage.EXPORT:
            publish(ctx, directory)

    # First submission has an invalid decimal so Block 12 sends it back to review.
    queue = client.get(f"/jobs/{job_id}/review").json()
    res = client.post(
        f"/jobs/{job_id}/review",
        json={
            "expected_revision": queue["revision"],
            "reviewer_id": "alice",
            "decisions": {
                "item-7-sample-1": {"status": "corrected", "value": "104..35", "reason": "Typo"},
                "extra-note": {"status": "confirmed_blank", "value": None, "reason": "Blank optional"},
            },
        },
    )
    assert res.status_code == 200
    assert res.json()["status"] == "queued"
    assert res.json()["active_stage"] == "validate_rules"

    worker.run_job(job_id, run_real_rules)
    after_bad_rule = client.get(f"/jobs/{job_id}").json()
    assert after_bad_rule["status"] == "needs_review"
    assert after_bad_rule["active_stage"] == "review"

    rules = client.get(after_bad_rule["rules_url"]).json()["rules"]
    assert rules["item-7-sample-1"]["status"] == "incomplete"
    assert rules["item-7-sample-1"]["reason"] == "invalid_decimal"

    # Re-open review: only the invalid decimal field is pending, showing the rule failure.
    retry_queue = client.get(after_bad_rule["review_url"]).json()
    assert list(retry_queue["fields"]) == ["item-7-sample-1"]
    assert retry_queue["fields"]["item-7-sample-1"]["rule_result"]["reason"] == "invalid_decimal"

    fixed = client.post(
        after_bad_rule["review_url"],
        json={
            "expected_revision": retry_queue["revision"],
            "reviewer_id": "alice",
            "decisions": {
                "item-7-sample-1": {"status": "corrected", "value": " 104.35 ", "reason": "Fixed decimal"},
            },
        },
    )
    assert fixed.status_code == 200
    assert fixed.json()["status"] == "queued"
    assert fixed.json()["active_stage"] == "validate_rules"

    worker.run_job(job_id, run_real_rules)
    done = client.get(f"/jobs/{job_id}").json()
    assert done["status"] == "completed"
    final_rules = client.get(done["rules_url"]).json()["rules"]
    assert final_rules["item-7-sample-1"]["status"] == "in_tolerance"
    assert final_rules["extra-note"]["status"] == "not_applicable"
