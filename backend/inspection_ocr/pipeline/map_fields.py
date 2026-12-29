"""Match report items and samples to versioned template destinations."""
import json
import re
from collections import defaultdict
from pathlib import Path

from ..schemas import Evidence, MappedField, Stage, StageIssue
from ..storage import artifact_path
from . import StageError

FIELD_KINDS = {"decimal", "identifier", "status", "text"}


def clean(text):
    """Keep lowercase letters and digits only, so 'B-No', 'B no' and 'bno' compare equal."""
    return re.sub(r"[^a-z0-9]", "", text.lower())


def issue(code, message):
    return StageIssue(stage=Stage.MAP_FIELDS, code=code, message=message)


def find_header(rows):
    """Find the row that numbers the sample columns 1, 2, 3, ...

    Returns (row_index, {column_index: sample_number}), or (None, {}) when
    no row has at least three consecutive sample numbers.
    """
    for row_index in sorted(rows):
        samples = {}
        for column, (_, cell) in sorted(rows[row_index].items()):
            text = cell.raw_text.strip()
            if re.fullmatch(r"[0-9]{1,2}", text):
                samples[column] = int(text)
        numbers = list(samples.values())
        if len(numbers) >= 3 and numbers == list(range(numbers[0], numbers[0] + len(numbers))):
            return row_index, samples
    return None, {}


def find_label_columns(rows, header_row):
    """Locate the Item and B-No columns from header text at or above the sample header."""
    columns = {}
    for row_index in sorted(rows):
        if row_index > header_row:
            break
        for column, (_, cell) in sorted(rows[row_index].items()):
            label = clean(cell.raw_text)
            if label == "item":
                columns.setdefault("item", column)
            elif label == "bno":
                columns.setdefault("bno", column)
    return columns.get("item"), columns.get("bno")


def build_tables(candidates, issues):
    """Group table-cell candidates into tables and index each table's rows by item."""
    grouped = defaultdict(lambda: defaultdict(dict))
    for candidate_id, cell in candidates.items():
        if cell.kind == "table_cell" and cell.row_index is not None and cell.column_index is not None:
            key = (cell.evidence.page_number, cell.source, str(cell.table_id))
            grouped[key][cell.row_index][cell.column_index] = (candidate_id, cell)

    tables = []
    for (page, _, table_id), rows in sorted(grouped.items()):
        name = f"page {page} table {table_id}"
        header_row, samples = find_header(rows)
        if header_row is None:
            issues.append(issue("table_header_not_found", f"No sample header row was found in {name}."))
            continue
        item_column, bno_column = find_label_columns(rows, header_row)
        if item_column is None:
            issues.append(issue("item_column_not_found", f"No Item column header was found in {name}."))
            continue
        items = defaultdict(list)
        for row_index in sorted(rows):
            cells = rows[row_index]
            if row_index <= header_row or item_column not in cells:
                continue
            item = cells[item_column][1].raw_text.strip()
            if item:
                bno = cells[bno_column][1].raw_text.strip() if bno_column in cells else None
                items[item].append((row_index, bno))
        tables.append({"rows": rows, "samples": samples, "items": items})
    return tables


def locate(tables, field):
    """Every (table, row_index) whose item, and B-No when the profile gives one, match."""
    wanted = field.get("drawing_number")
    hits = []
    for table in tables:
        for row_index, bno in table["items"].get(field["item"], []):
            if wanted is None or bno == wanted:
                hits.append((table, row_index))
    return hits


def crop_evidence(ctx):
    """Template-cell crops made by Block 5, keyed by field ID."""
    crops = {}
    for page, images in ctx.images.items():
        for crop in images.crops:
            if crop.kind == "template_cell" and crop.field_id:
                crops[crop.field_id] = Evidence(
                    page_number=page, box=crop.source_box, crop_ref=crop.original_ref
                )
    return crops


def map_field(field, sheet, tables, crops):
    def build(status, reason=None, candidate_id=None, evidence=None):
        return MappedField(
            field_kind=field["type"],
            item_id=field["item"],
            drawing_number=field.get("drawing_number"),
            sample_index=field["sample_index"],
            required=field["required"],
            worksheet=sheet,
            cell=field["destination_cell"],
            candidate_id=candidate_id,
            evidence=evidence or crops.get(field["id"]),
            mapping_status=status,
            reason=reason,
        )

    label = f"item {field['item']}"
    if field.get("drawing_number"):
        label += f", B-No {field['drawing_number']}"
    hits = locate(tables, field)
    if not hits:
        return build("missing", f"No report row matches {label}.")
    if len(hits) > 1:
        return build("ambiguous", f"{len(hits)} report rows match {label}.")
    table, row_index = hits[0]
    columns = [c for c, s in table["samples"].items() if s == field["sample_index"]]
    if len(columns) != 1:
        return build("missing", f"No column for sample {field['sample_index']} in the report table.")
    found = table["rows"][row_index].get(columns[0])
    if found is None:
        return build("missing", f"The report table has no cell for {label}, sample {field['sample_index']}.")
    candidate_id, cell = found
    return build("mapped", candidate_id=candidate_id, evidence=crops.get(field["id"]) or cell.evidence)


def run(ctx, directory: Path):
    """Block 7: decide which report cell belongs to each template field."""
    if not ctx.template.profile_ref:
        raise StageError("The job has no saved template profile.")
    path = artifact_path(directory, ctx.template.profile_ref)
    if path is None:
        raise StageError("The saved template profile is missing.")
    profile = json.loads(path.read_bytes())
    for field in profile["fields"]:
        if field["type"] not in FIELD_KINDS:
            raise StageError(
                f"Template field {field['id']} has unsupported type '{field['type']}'. "
                "Use decimal, identifier, status or text."
            )

    # This stage owns fields and its own issues, so a retry replaces them.
    issues = [i for i in ctx.issues if i.stage != Stage.MAP_FIELDS]
    tables = build_tables(ctx.candidates, issues)
    crops = crop_evidence(ctx)
    fields = {
        field["id"]: map_field(field, profile["sheet_name"], tables, crops)
        for field in profile["fields"]
    }
    ctx.fields = fields
    ctx.issues = issues