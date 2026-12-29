"""Check engineering tolerances and required fields after transcription is confirmed."""
import json
import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from ..schemas import RuleResult
from ..storage import artifact_path
from . import StageError

DECIMAL_TEXT = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$")


def parse_decimal(value):
    """Parse a strict finite decimal string, or return None if invalid."""
    if value is None or not isinstance(value, str):
        return None
    text = value.strip()
    if not DECIMAL_TEXT.fullmatch(text):
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def parse_limits(spec, field_id):
    """Read lower/upper decimal limits from a template field definition."""
    limits = spec.get("limits") or {}
    raw_lower = limits.get("lower")
    raw_upper = limits.get("upper")
    lower = parse_decimal(raw_lower) if raw_lower is not None else None
    upper = parse_decimal(raw_upper) if raw_upper is not None else None
    if raw_lower is not None and lower is None:
        raise StageError(f"Template field {field_id} has an invalid lower limit.")
    if raw_upper is not None and upper is None:
        raise StageError(f"Template field {field_id} has an invalid upper limit.")
    if lower is not None and upper is not None and lower > upper:
        raise StageError(f"Template field {field_id} has lower limit above upper limit.")
    return lower, upper


def trusted_value(verification, decision):
    """Return (value, confirmed_blank, confirmed).

    A human review decision overrides Block 9's automated verification.
    """
    if decision is not None:
        if decision.status in {"confirmed", "corrected"}:
            return decision.value.strip(), False, True
        if decision.status == "confirmed_blank":
            return None, True, True
        return None, False, False
    if verification is not None:
        if verification.status == "verified":
            return verification.value.strip(), False, True
        if verification.status == "verified_blank":
            return None, True, True
    return None, False, False


def check_field(field, spec, verification, decision):
    """Evaluate business rules for one confirmed field."""
    unit = spec.get("unit")
    lower, upper = parse_limits(spec, field_id=spec.get("id", "unknown"))

    def result(status, reason):
        return RuleResult(
            status=status,
            unit=unit,
            lower_limit=lower,
            upper_limit=upper,
            reason=reason,
        )

    value, is_blank, is_confirmed = trusted_value(verification, decision)
    if not is_confirmed:
        return result("incomplete", "unconfirmed_value")
    if is_blank:
        if field.required:
            return result("incomplete", "required_blank")
        return result("not_applicable", "optional_blank")

    if field.field_kind != "decimal":
        return result("not_applicable", "non_decimal_field")

    number = parse_decimal(value)
    if number is None:
        return result("incomplete", "invalid_decimal")
    if lower is None and upper is None:
        return result("not_applicable", "no_limits")
    if lower is not None and number < lower:
        return result("out_of_tolerance", "below_lower_limit")
    if upper is not None and number > upper:
        return result("out_of_tolerance", "above_upper_limit")
    return result("in_tolerance", "within_limits")


def run(ctx, directory: Path):
    """Block 12: check confirmed readings against template limits and required flags."""
    if not ctx.template.profile_ref:
        raise StageError("The job has no saved template profile.")
    path = artifact_path(directory, ctx.template.profile_ref)
    if path is None:
        raise StageError("The saved template profile is missing.")
    profile = json.loads(path.read_bytes())
    specs = {item["id"]: item for item in profile.get("fields", [])}

    results = {}
    has_incomplete = False
    for field_id, field in ctx.fields.items():
        spec = specs.get(field_id, {"id": field_id})
        checked = check_field(
            field,
            spec,
            ctx.verification.get(field_id),
            ctx.review_decisions.get(field_id),
        )
        results[field_id] = checked
        if checked.status == "incomplete":
            has_incomplete = True

    # This stage owns rule_results, so a retry replaces it cleanly.
    ctx.rule_results = results
    if has_incomplete:
        ctx.status = "needs_review"
