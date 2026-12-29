import json
from uuid import uuid4

from PIL import Image

from inspection_ocr.pipeline.verify_vision import run
from inspection_ocr.schemas import (
    BoundingBox,
    Candidate,
    Evidence,
    MappedField,
    PageImages,
    TemplateSelection,
    WorkflowContext,
)

FIELD = "item-7-sample-1"


def make_ctx(tmp_path, status="mapped", with_image=True):
    box = BoundingBox(x0=0.5, y0=0.25, x1=0.6, y1=0.3)
    evidence = Evidence(page_number=1, box=box)
    images = {}
    if with_image:
        page = tmp_path / "p1"
        page.mkdir()
        Image.new("RGB", (1000, 1400), "white").save(page / "original.png")
        images = {1: PageImages(original_ref="p1/original.png", alignment="not_attempted")}
    candidate = Candidate(
        raw_text="10480", source="ocr", evidence=evidence,
        kind="table_cell", table_id="t0", row_index=1, column_index=2,
    )
    field = MappedField(
        field_kind="decimal", item_id="7", drawing_number="32", sample_index=1,
        required=True, worksheet="Inspection", cell="J15",
        candidate_id="ocr-p1-t0-r1-c2", evidence=evidence, mapping_status=status,
    )
    return WorkflowContext(
        job_id=uuid4(), source_ref="report.png",
        template=TemplateSelection(template_id="t", revision="r"),
        images=images, candidates={"ocr-p1-t0-r1-c2": candidate}, fields={FIELD: field},
    )


def answer(state="read", text="10.13", field_id=FIELD):
    return json.dumps({"field_id": field_id, "state": state, "text": text})


class FakeModel:
    def __init__(self, content):
        self.content = content
        self.prompts = []

    def __call__(self, png, prompt):
        self.prompts.append(prompt)
        return "test-model", self.content


def test_reads_the_cell_crop_and_records_model_and_crop(tmp_path):
    ctx = make_ctx(tmp_path)
    model = FakeModel(answer())
    run(ctx, tmp_path, read=model)
    reading = ctx.vision_readings[FIELD]
    assert (reading.provider, reading.model, reading.state) == ("groq", "test-model", "read")
    assert reading.raw_text == "10.13"
    with Image.open(tmp_path / reading.crop_ref) as crop:
        assert crop.size == (100, 70)  # 0.5-0.6 of 1000 px wide, 0.25-0.3 of 1400 px high
    assert ctx.candidates["ocr-p1-t0-r1-c2"].raw_text == "10480"


def test_prompt_keeps_the_ocr_value_and_limits_out(tmp_path):
    ctx = make_ctx(tmp_path)
    model = FakeModel(answer())
    run(ctx, tmp_path, read=model)
    prompt = model.prompts[0]
    assert FIELD in prompt and "decimal" in prompt
    assert "10480" not in prompt
    assert "limit" not in prompt.lower() and "tolerance" not in prompt.lower()


def test_blank_cell_has_no_text(tmp_path):
    ctx = make_ctx(tmp_path)
    run(ctx, tmp_path, read=FakeModel(answer("blank", None)))
    reading = ctx.vision_readings[FIELD]
    assert reading.state == "blank" and reading.raw_text is None


def test_answer_for_another_field_is_unclear_and_reported(tmp_path):
    ctx = make_ctx(tmp_path)
    run(ctx, tmp_path, read=FakeModel(answer(field_id="item-8-sample-1")))
    assert ctx.vision_readings[FIELD].state == "unclear"
    assert [i.code for i in ctx.issues] == ["vision_invalid_answer"]
    assert ctx.issues[0].field_id == FIELD


def test_unreadable_answer_is_unclear_and_reported(tmp_path):
    ctx = make_ctx(tmp_path)
    run(ctx, tmp_path, read=FakeModel("I think it says 10.13"))
    assert ctx.vision_readings[FIELD].state == "unclear"
    assert ctx.issues[0].code == "vision_invalid_answer"


def test_reasoning_text_and_code_fences_are_ignored(tmp_path):
    ctx = make_ctx(tmp_path)
    content = "<think>the dot looks raised</think>\n```json\n" + answer() + "\n```"
    run(ctx, tmp_path, read=FakeModel(content))
    assert ctx.vision_readings[FIELD].raw_text == "10.13"
    assert ctx.issues == []


def test_only_mapped_fields_are_read(tmp_path):
    ctx = make_ctx(tmp_path, status="ambiguous")
    model = FakeModel(answer())
    run(ctx, tmp_path, read=model)
    assert model.prompts == [] and ctx.vision_readings == {}


def test_field_without_any_image_is_reported(tmp_path):
    ctx = make_ctx(tmp_path, with_image=False)
    model = FakeModel(answer())
    run(ctx, tmp_path, read=model)
    assert model.prompts == [] and ctx.vision_readings == {}
    assert [i.code for i in ctx.issues] == ["vision_no_crop"]


def test_retry_reuses_saved_answers(tmp_path):
    ctx = make_ctx(tmp_path)
    model = FakeModel(answer())
    run(ctx, tmp_path, read=model)
    run(ctx, tmp_path, read=model)
    assert len(model.prompts) == 1
    assert list(ctx.vision_readings) == [FIELD]