"""Regression tests for native evidence, table structure, and worker routing."""

from io import BytesIO
from uuid import uuid4

import pymupdf
import pytest
from PIL import Image

from inspection_ocr import worker
from inspection_ocr.pipeline import StageError, classify, extract_text
from inspection_ocr.schemas import (
    BoundingBox,
    Candidate,
    Evidence,
    PageRegion,
    WorkflowContext,
)


def context(tmp_path, pdf):
    pdf.save(tmp_path / "report.pdf")
    pdf.close()
    ctx = WorkflowContext(
        job_id=uuid4(),
        source_ref="report.pdf",
        template={"template_id": "test", "revision": "1"},
    )
    classify.run(ctx, tmp_path)
    return ctx


def test_sample_through_worker(backend, upload_files):
    client, _ = backend
    url = client.post("/jobs", files=upload_files).json()["status_url"]
    assert client.get(url + "/native-text").status_code == 409
    worker.run_job(url.split("/")[-1])
    status = client.get(url).json()
    assert status["active_stage"] == "verify_vision"
    result = client.get(status["native_text_url"]).json()
    assert result["ocr_fallbacks"] == [] and result["pages_processed"] == [1]
    fields = {v["label"]: v for v in result["field_values"].values()}
    assert fields["Part"]["raw_text"] == "EXAMPLE-001"
    reading = fields["Sample 1 (mm)"]
    assert reading["raw_text"] == "104.35"
    token = result["tokens"][reading["token_ids"][0]]
    assert token["raw_text"] == "104.35"
    assert token["evidence"] == reading["evidence"]
    assert [result["tokens"][k]["raw_text"] for k in reading["label_token_ids"]] == [
        "Sample",
        "1",
        "(mm)",
    ]
    assert any(
        v["raw_text"] == "104.35" and v["column_index"] == 1
        for v in result["table_cells"].values()
    )


@pytest.mark.parametrize("rotation", [0, 90, 270])
def test_ruled_table_geometry_and_raw_values(tmp_path, rotation):
    pdf = pymupdf.open()
    page = pdf.new_page(width=280, height=400)
    for x in (20, 110, 210):
        page.draw_line((x, 40), (x, 145))
    for y in (40, 75, 110, 145):
        page.draw_line((20, y), (210, y))
    for index, values in enumerate(
        [("Item", "Sample 2"), ("007", "-01.050"), ("008", "0.00")]
    ):
        for x, value in zip((32, 120), values, strict=True):
            page.insert_text((x, 65 + 35 * index), value)
    page.set_rotation(rotation)
    ctx = context(tmp_path, pdf)
    extract_text.run(ctx, tmp_path)
    cells = {
        (v.row_index, v.column_index): v
        for v in ctx.candidates.values()
        if v.kind == "table_cell"
    }
    assert len(cells) == 6
    assert cells[1, 0].raw_text == "007" and cells[2, 1].raw_text == "0.00"
    value = next(
        v
        for v in ctx.candidates.values()
        if v.kind == "field_value" and v.raw_text == "-01.050"
    )
    assert value.label == "Sample 2" and (value.row_index, value.column_index) == (1, 1)
    assert value.evidence.box == cells[1, 1].evidence.box
    for candidate in ctx.candidates.values():
        assert candidate.evidence.page_number == 1
        assert 0 <= candidate.evidence.box.x0 < candidate.evidence.box.x1 <= 1
    for word in ctx.candidates.values():
        if word.raw_text == "007" and word.kind == "token":
            region = next(
                r
                for r in ctx.pages[1].regions
                if r.region_id == word.evidence.region_id
            )
            assert word.evidence.box == region.box


def test_hidden_and_mixed_evidence_survives_retry(tmp_path):
    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((30, 50), "Part:AB-0001")
    page.insert_text((30, 50), "Part:ZZ-9999", render_mode=3)
    page.insert_text((30, 120), "stale")
    image = BytesIO()
    Image.new("RGB", (20, 20), "white").save(image, "PNG")
    page.insert_image(
        (20, 90, 120, 140), stream=image.getvalue(), keep_proportion=False
    )
    page = pdf.new_page()
    page.insert_text((50, 40), "Revision: 02")
    ctx = context(tmp_path, pdf)
    ctx.candidates["ocr-example"] = Candidate(
        raw_text="other",
        source="ocr",
        evidence=Evidence(page_number=1, box=classify.FULL_PAGE),
    )
    extract_text.run(ctx, tmp_path)
    assert ctx.native_extraction.pages_processed == [1, 2]
    assert ctx.candidates["ocr-example"].source == "ocr"
    assert {v.raw_text for v in ctx.candidates.values() if v.kind == "field_value"} == {
        "AB-0001",
        "02",
    }
    assert not any(
        "9999" in v.raw_text or "stale" in v.raw_text for v in ctx.candidates.values()
    )
    snapshot = ctx.model_dump_json()
    extract_text.run(ctx, tmp_path)
    assert ctx.model_dump_json() == snapshot
    ctx.source_ref = "missing.pdf"
    with pytest.raises(StageError, match="missing"):
        extract_text.run(ctx, tmp_path)
    assert ctx.model_dump_json() == snapshot.replace("report.pdf", "missing.pdf")


def test_unresolved_regions_keep_their_location(tmp_path):
    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((30, 55), "Part number:")
    ctx = context(tmp_path, pdf)
    empty = PageRegion(
        region_id="empty",
        route="native_text",
        box=BoundingBox(x0=0.6, y0=0.6, x1=0.9, y1=0.8),
    )
    ctx.pages[1].regions.append(empty)
    extract_text.run(ctx, tmp_path)
    fallbacks = ctx.native_extraction.ocr_fallbacks
    assert [(f.page_number, f.region_id, f.box) for f in fallbacks] == [
        (1, r.region_id, r.box) for r in ctx.pages[1].regions
    ]
    assert not any(v.kind == "field_value" for v in ctx.candidates.values())


def test_mixed_worker_keeps_ocr_route(backend, upload_files):
    client, _ = backend
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((30, 40), "Part EXAMPLE-001")
        image = BytesIO()
        Image.new("RGB", (20, 20), "white").save(image, "PNG")
        page.insert_image((30, 80, 110, 150), stream=image.getvalue())
        upload_files["report"] = ("mixed.pdf", pdf.tobytes())
    url = client.post("/jobs", files=upload_files).json()["status_url"]
    worker.run_job(url.split("/")[-1])
    status = client.get(url).json()
    assert status["active_stage"] == "ocr"
    result = client.get(status["native_text_url"]).json()
    assert [v["raw_text"] for v in result["field_values"].values()] == ["EXAMPLE-001"]


def test_required_blank_table_cell_is_routed_to_ocr(backend, upload_files):
    client, _ = backend
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=400)
        for x in (20, 100, 200):
            page.draw_line((x, 40), (x, 140))
        for y in (40, 70, 105, 140):
            page.draw_line((20, y), (200, y))
        for point, text in [
            ((25, 62), "Item"),
            ((105, 62), "Sample 1"),
            ((25, 94), "7"),
            ((25, 132), "8"),
        ]:
            page.insert_text(point, text)
        upload_files["report"] = ("blank.pdf", pdf.tobytes())
    url = client.post("/jobs", files=upload_files).json()["status_url"]
    worker.run_job(url.split("/")[-1])
    status = client.get(url).json()
    assert status["active_stage"] == "ocr"
    result = client.get(status["native_text_url"]).json()
    assert len(result["ocr_fallbacks"]) == 1
    assert result["ocr_fallbacks"][0]["box"] == pytest.approx(
        {"x0": 100 / 300, "y0": 70 / 400, "x1": 200 / 300, "y1": 105 / 400}
    )


def test_value_split_by_font_change(tmp_path):
    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((30, 60), "Sample 1:")
    page.insert_text((110, 60), "104.")
    page.insert_text(
        (110 + pymupdf.get_text_length("104.", fontsize=11), 60), "350", fontname="hebo"
    )
    ctx = context(tmp_path, pdf)
    extract_text.run(ctx, tmp_path)
    value = next(v for v in ctx.candidates.values() if v.kind == "field_value")
    assert value.raw_text == "104.350"
    assert [ctx.candidates[k].raw_text for k in value.token_ids] == ["104.", "350"]
