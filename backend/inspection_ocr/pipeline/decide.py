"""Decide whether a field is verified, a verified optional blank, or needs review."""
from pathlib import Path

from ..schemas import Verification


def judge(field, ocr_text, vision):
    """Apply the rules in order. The first rule that matches decides."""

    def review(reason):
        # A field that needs review never carries a value; a person supplies it.
        return Verification(status="needs_review", reason=reason)

    # Block 7 could not tie this field to exactly one report cell.
    if field.mapping_status != "mapped":
        return review(f"mapping_{field.mapping_status}")
    # Block 8 made no reading, for example because no image of the cell existed.
    if vision is None:
        return review("vision_missing")
    if vision.state == "unclear":
        return review("vision_unclear")

    # First reader: native PDF text or OCR. Second reader: the vision model.
    # Readings are compared exactly as written, so "10480" and "104.80" disagree.
    first = (ocr_text or "").strip()
    second = (vision.raw_text or "").strip()
    if not first and not second:
        if field.required:
            return review("required_blank")
        return Verification(status="verified_blank", reason="both_blank")
    if not first or not second:
        return review("blank_disagreement")
    if first == second:
        return Verification(status="verified", value=first, reason="ocr_and_vision_agree")
    return review("ocr_and_vision_disagree")


def run(ctx, directory: Path):
    """Block 9: compare the report reading with the independent vision reading."""
    verification = {}
    for field_id, field in ctx.fields.items():
        candidate = ctx.candidates.get(field.candidate_id) if field.candidate_id else None
        ocr_text = candidate.raw_text if candidate else None
        verification[field_id] = judge(field, ocr_text, ctx.vision_readings.get(field_id))

    # This stage owns verification, so a retry replaces it. ctx.status is left
    # alone: setting needs_review here would make the worker skip the fallback stage.
    ctx.verification = verification