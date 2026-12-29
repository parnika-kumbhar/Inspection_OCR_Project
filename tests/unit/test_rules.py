"""Unit tests for Block 12 business rule validation."""
import json
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from inspection_ocr.pipeline import StageError, validate_rules
from inspection_ocr.schemas import (
    MappedField,
    ReviewDecision,
    TemplateSelection,
    Verification,
    WorkflowContext,
)


def write_profile(directory, fields):
    profile = {
        "template_id": "test-template",
        "revision": "1",
        "sheet_name": "Inspection",
        "fields": fields,
    }
    (directory / "profile.json").write_text(json.dumps(profile), encoding="utf-8")


def make_ctx(fields):
    return WorkflowContext(
        job_id=uuid4(),
        status="processing",
        source_ref="report.pdf",
        template=TemplateSelection(
            template_id="test-template",
            revision="1",
            workbook_ref="workbook.xlsx",
            profile_ref="profile.json",
        ),
        fields=fields,
    )


def mapped(kind="decimal", required=True, cell="J15"):
    return MappedField(
        field_kind=kind,
        item_id="7",
        sample_index=1,
        required=required,
        worksheet="Inspection",
        cell=cell,
        mapping_status="mapped",
    )


def decision(status, value=None, reason="reviewed"):
    return ReviewDecision(
        status=status,
        value=value,
        reviewer_id="rev-1",
        decided_at=datetime(2026, 12, 22, 8, 0, tzinfo=UTC),
        reason=reason,
    )


@pytest.mark.parametrize("value,expected_status,expected_reason", [
    ("104.10", "in_tolerance", "within_limits"),
    ("104.35", "in_tolerance", "within_limits"),
    ("104.70", "in_tolerance", "within_limits"),
    ("104.099", "out_of_tolerance", "below_lower_limit"),
    ("104.80", "out_of_tolerance", "above_upper_limit"),
])
def test_decimal_limits_use_exact_boundaries(tmp_path, value, expected_status, expected_reason):
    write_profile(tmp_path, [{
        "id": "f1",
        "item": "7",
        "sample_index": 1,
        "destination_cell": "J15",
        "type": "decimal",
        "unit": "mm",
        "required": True,
        "limits": {"lower": "104.10", "upper": "104.70"},
    }])
    ctx = make_ctx({"f1": mapped()})
    ctx.verification["f1"] = Verification(status="verified", value=value, reason="ocr_and_vision_agree")

    validate_rules.run(ctx, tmp_path)

    result = ctx.rule_results["f1"]
    assert result.status == expected_status
    assert result.reason == expected_reason
    assert result.unit == "mm"
    assert result.lower_limit == Decimal("104.10")
    assert result.upper_limit == Decimal("104.70")
    assert ctx.status == "processing"


def test_human_decision_overrides_verification_and_out_of_tolerance_passes_stage(tmp_path):
    write_profile(tmp_path, [{
        "id": "f1",
        "item": "7",
        "sample_index": 1,
        "destination_cell": "J15",
        "type": "decimal",
        "unit": "mm",
        "required": True,
        "limits": {"lower": "104.10", "upper": "104.70"},
    }])
    ctx = make_ctx({"f1": mapped()})
    ctx.verification["f1"] = Verification(status="verified", value="104.35", reason="ocr_and_vision_agree")
    ctx.review_decisions["f1"] = decision("corrected", "104.90", "Corrected from crop")

    validate_rules.run(ctx, tmp_path)

    assert ctx.rule_results["f1"].status == "out_of_tolerance"
    assert ctx.rule_results["f1"].reason == "above_upper_limit"
    assert ctx.status == "processing"


@pytest.mark.parametrize("bad_value", ["104..35", "NaN", "Infinity", "104.35 mm", "1_000", "abc"])
def test_invalid_decimal_marks_incomplete_and_requests_review(tmp_path, bad_value):
    write_profile(tmp_path, [{
        "id": "f1",
        "item": "7",
        "sample_index": 1,
        "destination_cell": "J15",
        "type": "decimal",
        "required": True,
        "limits": {"lower": "104.10", "upper": "104.70"},
    }])
    ctx = make_ctx({"f1": mapped()})
    ctx.review_decisions["f1"] = decision("corrected", bad_value)

    validate_rules.run(ctx, tmp_path)

    assert ctx.rule_results["f1"].status == "incomplete"
    assert ctx.rule_results["f1"].reason == "invalid_decimal"
    assert ctx.status == "needs_review"


def test_blanks_unresolved_and_non_decimal_fields(tmp_path):
    write_profile(tmp_path, [
        {"id": "req_blank", "item": "1", "sample_index": 1, "destination_cell": "A1", "type": "decimal", "required": True},
        {"id": "opt_blank", "item": "2", "sample_index": 1, "destination_cell": "A2", "type": "decimal", "required": False},
        {"id": "unres", "item": "3", "sample_index": 1, "destination_cell": "A3", "type": "decimal", "required": True},
        {"id": "note", "item": "4", "sample_index": 1, "destination_cell": "A4", "type": "text", "required": True},
        {"id": "free_dec", "item": "5", "sample_index": 1, "destination_cell": "A5", "type": "decimal", "required": True},
    ])
    ctx = make_ctx({
        "req_blank": mapped("decimal", required=True, cell="A1"),
        "opt_blank": mapped("decimal", required=False, cell="A2"),
        "unres": mapped("decimal", required=True, cell="A3"),
        "note": mapped("text", required=True, cell="A4"),
        "free_dec": mapped("decimal", required=True, cell="A5"),
    })
    ctx.review_decisions["req_blank"] = decision("confirmed_blank")
    ctx.verification["opt_blank"] = Verification(status="verified_blank", reason="both_blank")
    ctx.review_decisions["unres"] = decision("unresolved")
    ctx.verification["note"] = Verification(status="verified", value="OK", reason="ocr_and_vision_agree")
    ctx.verification["free_dec"] = Verification(status="verified", value="12.5", reason="ocr_and_vision_agree")

    validate_rules.run(ctx, tmp_path)

    assert ctx.rule_results["req_blank"].status == "incomplete"
    assert ctx.rule_results["req_blank"].reason == "required_blank"
    assert ctx.rule_results["opt_blank"].status == "not_applicable"
    assert ctx.rule_results["opt_blank"].reason == "optional_blank"
    assert ctx.rule_results["unres"].status == "incomplete"
    assert ctx.rule_results["unres"].reason == "unconfirmed_value"
    assert ctx.rule_results["note"].status == "not_applicable"
    assert ctx.rule_results["note"].reason == "non_decimal_field"
    assert ctx.rule_results["free_dec"].status == "not_applicable"
    assert ctx.rule_results["free_dec"].reason == "no_limits"
    assert ctx.status == "needs_review"


def test_retry_after_fix_clears_previous_incomplete_result(tmp_path):
    write_profile(tmp_path, [{
        "id": "f1",
        "item": "7",
        "sample_index": 1,
        "destination_cell": "J15",
        "type": "decimal",
        "required": True,
        "limits": {"lower": "104.10", "upper": "104.70"},
    }])
    ctx = make_ctx({"f1": mapped()})
    ctx.review_decisions["f1"] = decision("corrected", "not-a-number")
    validate_rules.run(ctx, tmp_path)
    assert ctx.status == "needs_review"

    ctx.status = "processing"
    ctx.review_decisions["f1"] = decision("corrected", "104.35")
    validate_rules.run(ctx, tmp_path)
    assert ctx.rule_results["f1"].status == "in_tolerance"
    assert ctx.status == "processing"


def test_missing_profile_or_reversed_limits_raises_stage_error(tmp_path):
    ctx = make_ctx({"f1": mapped()})
    with pytest.raises(StageError, match="missing"):
        validate_rules.run(ctx, tmp_path)

    write_profile(tmp_path, [{
        "id": "f1",
        "item": "7",
        "sample_index": 1,
        "destination_cell": "J15",
        "type": "decimal",
        "required": True,
        "limits": {"lower": "105.00", "upper": "104.00"},
    }])
    with pytest.raises(StageError, match="lower limit above upper limit"):
        validate_rules.run(ctx, tmp_path)
