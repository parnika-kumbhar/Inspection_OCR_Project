import json
from uuid import uuid4

import pytest

from inspection_ocr.pipeline import StageError
from inspection_ocr.pipeline.map_fields import run
from inspection_ocr.schemas import (
    BoundingBox,
    Candidate,
    Evidence,
    TemplateSelection,
    WorkflowContext,
)

BOX = BoundingBox(x0=0.1, y0=0.1, x1=0.2, y1=0.2)
HEADER = ["Item", "B no", "1", "2", "3"]


def table(rows):
    """Make table-cell candidates from a list of rows of text."""
    result = {}
    for r, texts in enumerate(rows):
        for c, text in enumerate(texts):
            result[f"ocr-p1-t0-r{r}-c{c}"] = Candidate(
                raw_text=text,
                source="ocr",
                evidence=Evidence(page_number=1, box=BOX),
                kind="table_cell",
                table_id="t0",
                row_index=r,
                column_index=c,
            )
    return result


def field(item, drawing, sample, cell, kind="decimal"):
    return {
        "id": f"item-{item}-sample-{sample}",
        "item": item,
        "drawing_number": drawing,
        "sample_index": sample,
        "destination_cell": cell,
        "type": kind,
        "required": True,
    }


def make_ctx(tmp_path, rows, fields):
    profile = {"template_id": "t", "revision": "r", "sheet_name": "Inspection", "fields": fields}
    (tmp_path / "profile.json").write_text(json.dumps(profile), encoding="utf-8")
    return WorkflowContext(
        job_id=uuid4(),
        source_ref="report.pdf",
        template=TemplateSelection(template_id="t", revision="r", profile_ref="profile.json"),
        candidates=table(rows),
    )


ROWS = [HEADER, ["7", "32", "10480", "10.11", "10.09"], ["8", "37", "OK", "OK", "OK"]]


def test_reading_is_mapped_to_its_cell_with_raw_text_unchanged(tmp_path):
    ctx = make_ctx(tmp_path, ROWS, [field("7", "32", 1, "J15")])
    run(ctx, tmp_path)
    mapped = ctx.fields["item-7-sample-1"]
    assert mapped.mapping_status == "mapped"
    assert (mapped.worksheet, mapped.cell) == ("Inspection", "J15")
    assert ctx.candidates[mapped.candidate_id].raw_text == "10480"
    assert mapped.evidence.page_number == 1


def test_sample_column_is_found_from_the_header(tmp_path):
    ctx = make_ctx(tmp_path, ROWS, [field("7", "32", 3, "L15")])
    run(ctx, tmp_path)
    mapped = ctx.fields["item-7-sample-3"]
    assert ctx.candidates[mapped.candidate_id].raw_text == "10.09"


def test_wrong_b_no_is_missing_not_guessed(tmp_path):
    ctx = make_ctx(tmp_path, ROWS, [field("7", "99", 1, "J15")])
    run(ctx, tmp_path)
    mapped = ctx.fields["item-7-sample-1"]
    assert mapped.mapping_status == "missing"
    assert mapped.candidate_id is None
    assert "B-No 99" in mapped.reason


def test_two_matching_rows_are_ambiguous(tmp_path):
    rows = ROWS + [["7", "32", "10.20", "10.21", "10.22"]]
    ctx = make_ctx(tmp_path, rows, [field("7", "32", 1, "J15")])
    run(ctx, tmp_path)
    mapped = ctx.fields["item-7-sample-1"]
    assert mapped.mapping_status == "ambiguous"
    assert mapped.candidate_id is None


def test_unknown_sample_is_missing(tmp_path):
    ctx = make_ctx(tmp_path, ROWS, [field("7", "32", 5, "N15")])
    run(ctx, tmp_path)
    assert ctx.fields["item-7-sample-5"].mapping_status == "missing"


def test_table_without_sample_header_is_reported(tmp_path):
    rows = [["Item", "B no", "Reading"], ["7", "32", "10.13"]]
    ctx = make_ctx(tmp_path, rows, [field("7", "32", 1, "J15")])
    run(ctx, tmp_path)
    assert ctx.fields["item-7-sample-1"].mapping_status == "missing"
    assert [i.code for i in ctx.issues] == ["table_header_not_found"]


def test_retry_replaces_previous_results(tmp_path):
    ctx = make_ctx(tmp_path, ROWS, [field("7", "32", 1, "J15")])
    run(ctx, tmp_path)
    run(ctx, tmp_path)
    assert list(ctx.fields) == ["item-7-sample-1"]
    assert ctx.issues == []


def test_unsupported_field_type_is_rejected(tmp_path):
    ctx = make_ctx(tmp_path, ROWS, [field("7", "32", 1, "J15", kind="ok_ng")])
    with pytest.raises(StageError):
        run(ctx, tmp_path)