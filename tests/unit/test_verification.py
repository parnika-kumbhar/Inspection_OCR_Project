"""Check disagreements, required blanks, and fallback proposals."""
import json
from uuid import uuid4

import pytest
from PIL import Image

from inspection_ocr.pipeline import StageError, decide, fallback
from inspection_ocr.schemas import (
    BoundingBox,
    Candidate,
    Evidence,
    MappedField,
    TemplateSelection,
    VisionReading,
    WorkflowContext,
)

# Sample IDs, named like the team's example job in tests/fixtures/workflow_context.json.
FIELD = "item-7-sample-1"  # the template field being checked
CELL = "ocr-p1-t0-r1-c2"  # the report cell OCR read it from (page 1, table 0, row 1, column 2)
CROP = "vision/item-7-sample-1-groq.png"  # the cell image Block 8 sent to Groq


def make_ctx(ocr="104.35", vision=("read", "104.35"), required=True, status="mapped"):
    """One field read by OCR and by Block 8. vision=None means Block 8 made no reading."""
    # Where the cell is on the page, as fractions of the page width and height.
    box = BoundingBox(x0=0.5, y0=0.25, x1=0.6, y1=0.3)
    evidence = Evidence(page_number=1, box=box)
    # Reader A: the text OCR (or the native PDF) found in the cell.
    candidate = Candidate(
        raw_text=ocr, source="ocr", evidence=evidence,
        kind="table_cell", table_id="t0", row_index=1, column_index=2,
    )
    # The template field, linked to that cell only when Block 7 mapped it.
    field = MappedField(
        field_kind="decimal", item_id="7", drawing_number="32", sample_index=1,
        required=required, worksheet="Inspection", cell="J15",
        candidate_id=CELL if status == "mapped" else None,
        evidence=evidence, mapping_status=status,
    )
    # Reader B: what Block 8 (Groq) saw in the cell image.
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
    """Build a job, run Block 9 on it, and return the decision for the field."""
    ctx = make_ctx(**options)
    decide.run(ctx, tmp_path)
    return ctx.verification[FIELD]


def test_agreeing_readings_are_verified(tmp_path):
    # Both readers see 104.35 (spaces around OCR text are ignored), so the value is trusted.
    result = decided(tmp_path, ocr=" 104.35 ")
    assert (result.status, result.value, result.reason) == ("verified", "104.35", "ocr_and_vision_agree")


@pytest.mark.parametrize(("ocr", "seen"), [("10480", "104.80"), ("104.8", "104.80")])
def test_disagreeing_readings_need_review(tmp_path, ocr, seen):
    # A missing decimal point or a dropped zero is never corrected: a person must check it.
    result = decided(tmp_path, ocr=ocr, vision=("read", seen))
    assert (result.status, result.value, result.reason) == ("needs_review", None, "ocr_and_vision_disagree")


@pytest.mark.parametrize(("ocr", "vision", "required", "status", "reason"), [
    ("", ("blank", None), True, "needs_review", "required_blank"),
    ("", ("blank", None), False, "verified_blank", "both_blank"),
    ("", ("read", "104.35"), True, "needs_review", "blank_disagreement"),
    ("104.35", ("blank", None), False, "needs_review", "blank_disagreement"),
])
def test_blank_cells(tmp_path, ocr, vision, required, status, reason):
    # Only an optional cell that both readers see as empty is accepted as blank.
    result = decided(tmp_path, ocr=ocr, vision=vision, required=required)
    assert (result.status, result.value, result.reason) == (status, None, reason)


def test_unclear_or_missing_vision_needs_review(tmp_path):
    # Without a clear second reading there is nothing to confirm the OCR text against.
    assert decided(tmp_path, vision=("unclear", None)).reason == "vision_unclear"
    assert decided(tmp_path, vision=None).reason == "vision_missing"


def test_unmapped_fields_need_review(tmp_path):
    # Block 7 could not link the field to one cell, so there is no value to check.
    assert decided(tmp_path, status="ambiguous", vision=None).reason == "mapping_ambiguous"
    assert decided(tmp_path, status="missing", vision=None).reason == "mapping_missing"


def test_retry_gives_the_same_result_and_leaves_status_alone(tmp_path):
    # Running Block 9 again gives the same decisions, and the job status is not touched.
    ctx = make_ctx(ocr="10480", vision=("read", "104.80"))
    decide.run(ctx, tmp_path)
    first = dict(ctx.verification)
    decide.run(ctx, tmp_path)
    assert ctx.verification == first
    assert ctx.status == "queued"  # needs_review here would skip the fallback stage


# ---- Block 10: fallback proposals ----
# These tests use a fake Qwen (FakeModel), so they need no Ollama and no network.


def answer(state="read", text="104.80", field_id=FIELD):
    """The JSON reply the model is asked to give (same format as Block 8)."""
    return json.dumps({"field_id": field_id, "state": state, "text": text})


class FakeModel:
    """Stands in for providers.qwen.read_image and remembers every prompt it was sent."""

    def __init__(self, content):
        self.content = content
        self.prompts = []

    def __call__(self, png, prompt):
        self.prompts.append(prompt)
        return "test-model", self.content


def needs_review(tmp_path, with_crop=True):
    """OCR says 10480 and Groq says 104.80, so Block 9 sends the field to review."""
    ctx = make_ctx(ocr="10480", vision=("read", "104.80"))
    decide.run(ctx, tmp_path)
    if with_crop:
        # Block 8's saved crop of the cell, which the fallback reuses.
        (tmp_path / "vision").mkdir()
        Image.new("RGB", (100, 70), "white").save(tmp_path / CROP)
    return ctx


def test_fallback_reads_only_fields_that_need_review(tmp_path):
    # Both readings agree, so Block 9 verifies the field and Qwen is never asked.
    ctx = make_ctx()
    decide.run(ctx, tmp_path)
    model = FakeModel(answer())
    fallback.run(ctx, tmp_path, read=model)
    assert model.prompts == [] and ctx.fallback_readings == {}


def test_fallback_records_a_proposal_and_never_a_final_value(tmp_path):
    # Qwen reads the cell, and its answer is saved as a proposal next to Block 9's decision.
    ctx = needs_review(tmp_path)
    before = dict(ctx.verification)
    fallback.run(ctx, tmp_path, read=FakeModel(answer()))
    reading = ctx.fallback_readings[FIELD]
    assert (reading.provider, reading.model, reading.state) == ("qwen", "test-model", "read")
    assert (reading.raw_text, reading.crop_ref) == ("104.80", CROP)  # the same crop Block 8 read
    # Qwen's answer is only a suggestion: Block 9's decision is unchanged and has no value.
    assert ctx.verification == before
    assert ctx.verification[FIELD].value is None
    # The stage must not set needs_review itself; the worker's review stage does that.
    assert ctx.status == "queued"


def test_fallback_prompt_keeps_earlier_readings_out(tmp_path):
    # Neither the OCR text nor Groq's text is shown to Qwen, so its reading stays independent.
    ctx = needs_review(tmp_path)
    model = FakeModel(answer())
    fallback.run(ctx, tmp_path, read=model)
    prompt = model.prompts[0]
    assert FIELD in prompt
    assert "10480" not in prompt and "104.80" not in prompt


def test_fallback_retry_reuses_its_own_saved_answer(tmp_path):
    # Running the stage twice asks the model once: the answer is saved under fallback/.
    ctx = needs_review(tmp_path)
    model = FakeModel(answer())
    fallback.run(ctx, tmp_path, read=model)
    fallback.run(ctx, tmp_path, read=model)
    assert len(model.prompts) == 1
    assert len(list((tmp_path / "fallback").glob("*.json"))) == 1
    assert list((tmp_path / "vision").glob("*.json")) == []  # never mixed with Block 8's answers


def test_fallback_provider_failure_fails_the_stage(tmp_path):
    # If Ollama is down, the stage fails like Block 8 does, and the job can be retried.
    def unavailable(png, prompt):
        raise StageError("Qwen fallback is unavailable. Check that Ollama is running, then retry the job.")

    ctx = needs_review(tmp_path)
    with pytest.raises(StageError):
        fallback.run(ctx, tmp_path, read=unavailable)


def test_fallback_field_without_any_image_is_reported(tmp_path):
    # No Block 8 crop and no page image: nothing to send, so an issue is recorded instead.
    ctx = needs_review(tmp_path, with_crop=False)
    model = FakeModel(answer())
    fallback.run(ctx, tmp_path, read=model)
    assert model.prompts == [] and ctx.fallback_readings == {}
    assert [i.code for i in ctx.issues] == ["fallback_no_crop"]


def test_fallback_unreadable_answer_is_unclear_and_reported(tmp_path):
    # An answer that is not the expected JSON is saved as unclear and reported.
    ctx = needs_review(tmp_path)
    fallback.run(ctx, tmp_path, read=FakeModel("I think it says 104.80"))
    assert ctx.fallback_readings[FIELD].state == "unclear"
    assert [i.code for i in ctx.issues] == ["fallback_invalid_answer"]