"""Resolve server-registered pairs or snapshot a newly uploaded pair."""
import json
import shutil

from jsonschema import Draft202012Validator

from .config import MAX_FILE_BYTES, MAX_PROFILE_BYTES, ROOT
from .storage import invalid, save_upload, validate_workbook

SCHEMA = Draft202012Validator(json.loads((ROOT / "template_profiles/profile.schema.json").read_bytes()))


def registered_templates():
    entries = json.loads((ROOT / "template_profiles/registry.json").read_bytes())
    result = {}
    for entry in entries:
        profile = ROOT / entry["profile"]
        workbook = ROOT / entry["workbook"]
        data = json.loads(profile.read_bytes())
        key = (data["template_id"], data["revision"])
        if key in result or not workbook.is_file():
            raise RuntimeError("Invalid registered template configuration.")
        result[key] = (profile, workbook)
    return result


def snapshot_template(directory, workbook, profile, template_id, revision, part_number):
    if template_id is not None:
        if workbook or profile:
            raise invalid("template_id", "Choose a registered template or upload a workbook and profile.")
        pair = registered_templates().get((template_id, revision))
        if pair is None:
            raise invalid("template_id", "Unknown template or revision.")
        profile_path = directory / "profile.json"
        workbook_path = directory / "workbook.xlsx"
        shutil.copyfile(pair[0], profile_path)
        shutil.copyfile(pair[1], workbook_path)
    else:
        if workbook is None:
            raise invalid("workbook", "Choose an XLSX workbook.")
        if profile is None:
            raise invalid("profile", "Choose its JSON mapping profile.")
        workbook_path = save_upload(workbook, directory, "workbook", [".xlsx"], MAX_FILE_BYTES)
        profile_path = save_upload(profile, directory, "profile", [".json"], MAX_PROFILE_BYTES)
    try:
        data = json.loads(profile_path.read_bytes())
        error = next(SCHEMA.iter_errors(data), None)
    except (ValueError, RecursionError) as exc:
        raise invalid("profile", "Choose a valid JSON mapping profile.") from exc
    if error or not data["fields"] or any(not data[k].strip() for k in ("template_id", "revision", "sheet_name")):
        raise invalid("profile", "The mapping profile must match the template schema and contain mapped fields.")
    if "part_number" in data and not data["part_number"].strip():
        raise invalid("profile", "The profile part number cannot be blank.")
    layouts = data.get("alignment_pages", [])
    layout_pages = {page["page_number"] for page in layouts}
    if len(layout_pages) != len(layouts):
        raise invalid("profile", "Each page can have only one alignment layout.")
    roi_fields = set()
    for field in data["fields"]:
        if roi := field.get("source_roi"):
            box = roi["box"]
            if (roi["page_number"] not in layout_pages or box["x0"] >= box["x1"] or box["y0"] >= box["y1"]
                    or field["id"] in roi_fields):
                raise invalid("profile", "Each source ROI needs a unique field, positive area and matching page layout.")
            roi_fields.add(field["id"])
    if revision and revision != data["revision"]:
        raise invalid("revision", "Revision differs from the mapping profile.")
    if part_number and data.get("part_number") and part_number != data["part_number"]:
        raise invalid("part_number", "Part number differs from the mapping profile.")
    validate_workbook(workbook_path, data["sheet_name"])
    return data
