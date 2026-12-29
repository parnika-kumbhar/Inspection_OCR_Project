"""Block 13: publish a verified workbook and a traceable JSON audit."""
import hashlib
import json
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell
from openpyxl.utils.cell import coordinate_to_tuple

from ..schemas import ExportArtifact
from ..storage import artifact_path
from . import StageError
from .validate_rules import check_field, parse_decimal, trusted_value


def plan(ctx, directory):
    """Verify the snapshot, mapping and trusted readings before touching the template."""
    profile_path = artifact_path(directory, ctx.template.profile_ref)
    if profile_path is None:
        raise StageError("The saved template profile is missing.")
    profile = json.loads(profile_path.read_bytes())
    specs = {item["id"]: item for item in profile["fields"]}
    if (not specs or len(specs) != len(profile["fields"]) or
            specs.keys() != ctx.fields.keys() or specs.keys() != ctx.rule_results.keys()):
        raise StageError("The export requires a unique mapping and rule result for every profile field.")
    destinations = set()
    rows = {}
    for field_id, spec in specs.items():
        field = ctx.fields[field_id]
        verification = ctx.verification.get(field_id)
        decision = ctx.review_decisions.get(field_id)
        value, blank, confirmed = trusted_value(verification, decision)
        if (not confirmed or (decision is None and field.mapping_status != "mapped")
                or (blank and field.required)):
            raise StageError(f"Field {field_id} is not ready for export.")
        if (field.worksheet != profile["sheet_name"] or field.cell != spec["destination_cell"]
                or field.field_kind != spec["type"] or field.required != spec["required"]):
            raise StageError(f"Field {field_id} does not match the saved template mapping.")
        checked = check_field(field, spec, verification, decision)
        if checked.status == "incomplete" or checked != ctx.rule_results[field_id]:
            raise StageError(f"Field {field_id} requires up-to-date rule validation.")
        destination = (field.worksheet, field.cell)
        if destination in destinations:
            raise StageError(f"Duplicate destination for field {field_id}.")
        destinations.add(destination)
        rows[field_id] = {
            "worksheet": field.worksheet, "cell": field.cell,
            "value": value, "confirmed_blank": blank,
            "source": "human_review" if decision else "automated_verification",
            "mapping": field.model_dump(mode="json"),
            "candidate": (ctx.candidates[field.candidate_id].model_dump(mode="json")
                          if field.candidate_id else None),
            "verification": verification.model_dump(mode="json") if verification else None,
            "vision_reading": (ctx.vision_readings[field_id].model_dump(mode="json")
                               if field_id in ctx.vision_readings else None),
            "fallback_reading": (ctx.fallback_readings[field_id].model_dump(mode="json")
                                 if field_id in ctx.fallback_readings else None),
            "review_decision": decision.model_dump(mode="json") if decision else None,
            "rule_result": checked.model_dump(mode="json"),
        }
    return rows


def fill_workbook(template, target, rows):
    """Preserve the workbook layout; only overwrite explicitly mapped value cells."""
    book = load_workbook(template, keep_links=False)
    try:
        for field_id, row in rows.items():
            sheet, address = row["worksheet"], row["cell"]
            try:
                r, c = coordinate_to_tuple(address)
                if not (1 <= r <= 1048576 and 1 <= c <= 16384):
                    raise ValueError()
                cell = book[sheet].cell(r, c)
            except (KeyError, ValueError, TypeError) as exc:
                raise StageError(f"Invalid workbook destination for {field_id}.") from exc
            if isinstance(cell, MergedCell) or cell.data_type == "f":
                raise StageError(f"Destination for {field_id} is a merged or formula cell.")
            value = row["value"]
            if value is None:
                cell.value = None
            elif row["mapping"]["field_kind"] == "decimal":
                number = parse_decimal(value)
                if number is None:
                    raise StageError(f"Field {field_id} is not a valid decimal.")
                # Excel stores only about 15 significant digits. Keep exceptional
                # values as literal text rather than silently rounding a measurement.
                digits = len(number.as_tuple().digits)
                if digits > 15 or (number and not -307 <= number.adjusted() <= 307):
                    cell.value = value
                    cell.data_type = "s"
                else:
                    cell.value = number
            else:
                if len(value) > 32767:
                    raise StageError(f"Field {field_id} exceeds Excel's text limit.")
                cell.value = value
                # OCR/reviewer text is data, never a formula or an Excel error value.
                cell.data_type = "s"
        book.save(target)
    finally:
        book.close()


def run(ctx, directory: Path):
    """Export only after review and rules; never infer product approval."""
    if set(ctx.requested_exports) != {"xlsx"}:
        raise StageError("Only Excel export is currently configured; Google Sheets is not enabled.")
    template = artifact_path(directory, ctx.template.workbook_ref)
    if template is None:
        raise StageError("The saved template workbook is missing.")
    rows = plan(ctx, directory)
    report = directory / "verified-report.xlsx"
    audit = directory / "export-audit.json"
    report_tmp = directory / ".verified-report.tmp.xlsx"
    audit_tmp = directory / ".export-audit.tmp.json"
    try:
        fill_workbook(template, report_tmp, rows)
        record = {
            "job_id": str(ctx.job_id), "workflow_revision": ctx.revision,
            "part_number": ctx.part_number, "source_ref": ctx.source_ref,
            "template": ctx.template.model_dump(mode="json"),
            "report_ref": report.name,
            "report_sha256": hashlib.sha256(report_tmp.read_bytes()).hexdigest(),
            "fields": rows, "issues": [issue.model_dump(mode="json") for issue in ctx.issues],
            "raw_ocr_refs": ctx.raw_ocr_refs,
            "notice": "Confirmed transcription and tolerance results are not product approval.",
        }
        audit_tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
        report_tmp.replace(report)
        audit_tmp.replace(audit)
    finally:
        report_tmp.unlink(missing_ok=True)
        audit_tmp.unlink(missing_ok=True)
    ctx.exports = {"xlsx": ExportArtifact(format="xlsx", report_ref=report.name, audit_ref=audit.name)}
