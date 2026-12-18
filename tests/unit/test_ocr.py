import json
from pathlib import Path
from uuid import uuid4

import pytest
from PIL import Image

from inspection_ocr.pipeline.ocr import normalize_azure, run
from inspection_ocr.schemas import PageImages, TemplateSelection, WorkflowContext

from inspection_ocr.pipeline.ocr import normalize_azure

FIXTURE = Path(__file__).parents[1] / "fixtures" / "azure_layout.json"


@pytest.fixture
def result():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_table_cell_keeps_raw_text_and_position(result):
    candidates, problems = normalize_azure(result)
    cell = candidates["ocr-p1-t0-r1-c2"]
    assert problems == []
    assert cell.raw_text == "10480"
    assert (cell.table_id, cell.row_index, cell.column_index) == ("t0", 1, 2)
    assert cell.confidence is None
    assert cell.evidence.page_number == 1
    assert cell.evidence.box.x0 == pytest.approx(0.5)
    assert cell.evidence.box.y0 == pytest.approx(360 / 1400)


def test_decimal_text_is_not_changed(result):
    candidates, _ = normalize_azure(result)
    assert candidates["ocr-p1-t0-r1-c3"].raw_text == "104.55"


def test_words_keep_confidence(result):
    candidates, _ = normalize_azure(result)
    word = candidates["ocr-p1-w0"]
    assert word.raw_text == "10480"
    assert word.kind == "token"
    assert word.confidence == pytest.approx(0.62)

    def make_job(directory, shift_x):
    """A one-page job whose processed image is shifted `shift_x` px from the original."""
    page = directory / "p1"
    page.mkdir()
    Image.new("RGB", (1000, 1400), "white").save(page / "processed.png")
    (page / "transform.json").write_text(json.dumps({
        "processed_to_original": [[1, 0, shift_x], [0, 1, 0], [0, 0, 1]],
        "original_size": [1000, 1400],
    }), encoding="utf-8")
    return WorkflowContext(
        job_id=uuid4(),
        source_ref="report.png",
        template=TemplateSelection(template_id="t", revision="r"),
        images={1: PageImages(
            original_ref="p1/original.png",
            processed_ref="p1/processed.png",
            transform_ref="p1/transform.json",
            alignment="aligned",
        )},
    )


def test_run_converts_boxes_to_original_page_and_saves_raw_response(tmp_path, result):
    ctx = make_job(tmp_path, shift_x=100)
    run(ctx, tmp_path, analyze=lambda data: result)
    cell = ctx.candidates["ocr-p1-t0-r1-c2"]
    assert cell.raw_text == "10480"
    assert cell.evidence.box.x0 == pytest.approx(0.6)  # (500 + 100) / 1000
    assert (tmp_path / ctx.raw_ocr_refs[1][0]).is_file()


def test_run_reuses_saved_response_and_leaves_no_duplicates(tmp_path, result):
    ctx = make_job(tmp_path, shift_x=0)
    calls = []

    def analyze(data):
        calls.append(1)
        return result

    run(ctx, tmp_path, analyze=analyze)
    first = set(ctx.candidates)
    run(ctx, tmp_path, analyze=analyze)
    assert len(calls) == 1
    assert set(ctx.candidates) == first