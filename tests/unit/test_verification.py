"""Check disagreements, required blanks, and fallback proposals."""
from uuid import uuid4

import pytest

from inspection_ocr.pipeline import decide
from inspection_ocr.schemas import (
    BoundingBox,
    Candidate,
    Evidence,
    MappedField,
    TemplateSelection,
    VisionReading,
    WorkflowContext,
)

FIELD = "item-7-sample-1"
CELL = "ocr-p1-t0-r1-c2"
CROP = "vision/item-7-sample-1-groq.png"


def make_ctx(ocr="104.35", vision=("read", "104.35"), required=True, status="mapped"):
    """One field read by OCR and by Block 8. vision=None means Block 8 made no reading."""
    box = BoundingBox(x0=0.5, y0=0.25, x1=0.6, y1=0.3)
    evidence = Evidence(page_number=1, box=box)
    candidate = Candidate(
        raw_text=ocr, source="ocr", evidence=evidence,
        kind="table_cell", table_id="t0", row_index=1, column_index=2,
    )
    field = MappedField(
        field_kind="decimal", item_id="7", drawing_number="32", sample_index=1,
        required=required, worksheet="Inspection", cell="J15",
        candidate_id=CELL if status == "mapped" else None,
        evidence=evidence, mapping_status=status,
    )
    readings = {}
    if vision is not None:
        state, text = vision
        readings[FIELD] = VisionReading(
            provider="groq", model="groq-model", state=state, raw_text=text, crop_ref=CROP,
        )
    return WorkflowContext(
        job_id=uuid4(), source_ref="report.png",
        template=TemplateSelection(template_id="t", revision="r"),
        candidates={CELL: candidate}, fields={FIELD: field}, vision_readings=readings,
    )


def decided(tmp_path, **options):
    ctx = make_ctx(**options)
    decide.run(ctx, tmp_path)
    return ctx.verification[FIELD]


def test_agreeing_readings_are_verified(tmp_path):
    result = decided(tmp_path, ocr=" 104.35 ")
    assert (result.status, result.value, result.reason) == ("verified", "104.35", "ocr_and_vision_agree")


@pytest.mark.parametrize(("ocr", "seen"), [("10480", "104.80"), ("104.8", "104.80")])
def test_disagreeing_readings_need_review(tmp_path, ocr, seen):
    result = decided(tmp_path, ocr=ocr, vision=("read", seen))
    assert (result.status, result.value, result.reason) == ("needs_review", None, "ocr_and_vision_disagree")


@pytest.mark.parametrize(("ocr", "vision", "required", "status", "reason"), [
    ("", ("blank", None), True, "needs_review", "required_blank"),
    ("", ("blank", None), False, "verified_blank", "both_blank"),
    ("", ("read", "104.35"), True, "needs_review", "blank_disagreement"),
    ("104.35", ("blank", None), False, "needs_review", "blank_disagreement"),
])
def test_blank_cells(tmp_path, ocr, vision, required, status, reason):
    result = decided(tmp_path, ocr=ocr, vision=vision, required=required)
    assert (result.status, result.value, result.reason) == (status, None, reason)


def test_unclear_or_missing_vision_needs_review(tmp_path):
    assert decided(tmp_path, vision=("unclear", None)).reason == "vision_unclear"
    assert decided(tmp_path, vision=None).reason == "vision_missing"


def test_unmapped_fields_need_review(tmp_path):
    assert decided(tmp_path, status="ambiguous", vision=None).reason == "mapping_ambiguous"
    assert decided(tmp_path, status="missing", vision=None).reason == "mapping_missing"


def test_retry_gives_the_same_result_and_leaves_status_alone(tmp_path):
    ctx = make_ctx(ocr="10480", vision=("read", "104.80"))
    decide.run(ctx, tmp_path)
    first = dict(ctx.verification)
    decide.run(ctx, tmp_path)
    assert ctx.verification == first
    assert ctx.status == "queued"  # needs_review here would skip the fallback stage