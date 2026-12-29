import json
from uuid import uuid4

import pytest
from openpyxl import Workbook, load_workbook

from inspection_ocr.pipeline import StageError
from inspection_ocr.pipeline import export, validate_rules
from inspection_ocr.schemas import MappedField, TemplateSelection, Verification, WorkflowContext


def context(directory):
    book = Workbook()
    sheet = book.active
    sheet.title = "Inspection"
    sheet["A1"] = "Original header"
    sheet["B1"] = "=SUM(J15)"
    sheet["J15"].number_format = "0.00"
    sheet["L15"] = "stale"
    book.save(directory / "workbook.xlsx")
    fields = [
        {"id": "reading", "type": "decimal", "required": True, "destination_cell": "J15",
         "limits": {"lower": "104.10", "upper": "104.70"}, "unit": "mm"},
        {"id": "identifier", "type": "identifier", "required": True, "destination_cell": "K15"},
        {"id": "blank", "type": "text", "required": False, "destination_cell": "L15"},
    ]
    (directory / "profile.json").write_text(json.dumps({"fields": fields, "sheet_name": "Inspection"}))
    ctx = WorkflowContext(job_id=uuid4(), source_ref="report.pdf",
                          template=TemplateSelection(template_id="t", revision="1",
                                                     workbook_ref="workbook.xlsx", profile_ref="profile.json"))
    ctx.fields = {f["id"]: MappedField(field_kind=f["type"], required=f["required"], worksheet="Inspection",
                                      cell=f["destination_cell"], mapping_status="mapped") for f in fields}
    ctx.verification = {
        "reading": Verification(status="verified", value="104.80", reason="matched"),
        "identifier": Verification(status="verified", value="=1+2", reason="matched"),
        "blank": Verification(status="verified_blank", reason="both_blank"),
    }
    validate_rules.run(ctx, directory)
    return ctx


def test_verified_cells_and_audit_preserve_template(tmp_path):
    ctx = context(tmp_path)
    export.run(ctx, tmp_path)
    artifact = ctx.exports["xlsx"]
    book = load_workbook(tmp_path / artifact.report_ref)
    sheet = book["Inspection"]
    assert sheet["J15"].value == 104.80
    assert sheet["J15"].number_format == "0.00"
    assert sheet["K15"].value == "=1+2" and sheet["K15"].data_type == "s"
    assert sheet["L15"].value is None
    assert sheet["A1"].value == "Original header" and sheet["B1"].data_type == "f"
    assert load_workbook(tmp_path / "workbook.xlsx")["Inspection"]["L15"].value == "stale"
    audit = json.loads((tmp_path / artifact.audit_ref).read_bytes())
    assert audit["fields"]["reading"]["rule_result"]["status"] == "out_of_tolerance"
    assert audit["fields"]["reading"]["value"] == "104.80"
    assert audit["fields"]["blank"]["confirmed_blank"] is True
    assert "not product approval" in audit["notice"]
    export.run(ctx, tmp_path)
    assert ctx.exports["xlsx"] == artifact


def test_unresolved_or_stale_fields_do_not_publish(tmp_path):
    ctx = context(tmp_path)
    ctx.verification["reading"] = Verification(status="needs_review", reason="unclear")
    with pytest.raises(StageError, match="not ready"):
        export.run(ctx, tmp_path)
    assert not ctx.exports
    assert not (tmp_path / "verified-report.xlsx").exists()


def test_mapping_mismatch_is_rejected(tmp_path):
    ctx = context(tmp_path)
    ctx.fields["reading"].cell = "A1"
    with pytest.raises(StageError, match="mapping"):
        export.run(ctx, tmp_path)


def test_google_is_explicitly_unsupported(tmp_path):
    ctx = context(tmp_path)
    ctx.requested_exports = ["google_sheets"]
    with pytest.raises(StageError, match="Google Sheets"):
        export.run(ctx, tmp_path)
