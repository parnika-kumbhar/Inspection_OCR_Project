import json
from pathlib import Path

import pytest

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