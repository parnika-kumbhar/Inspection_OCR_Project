"""Extract word evidence, labelled values and table-cell candidates from routed PDF text."""

import json
import re
from dataclasses import dataclass
from pathlib import Path

import pymupdf

from ..schemas import Candidate, Evidence, NativeExtraction, WorkflowContext
from ..storage import artifact_path
from . import StageError
from .classify import display_box, traced_runs

LABEL = re.compile(
    r"\b(?:part(?:\s+(?:number|no\.?))?|item(?:\s+(?:number|no\.?))?|drawing(?:\s+(?:number|no\.?))?"
    r"|b[- ]?no\.?|revision|rev\.?|status|sample\s+\d+(?:\s*\([^()]{1,16}\))?)(?!\w)",
    re.IGNORECASE,
)
IDENTIFIER = re.compile(r"[\w]+(?:[./-][\w]+)*")
READING = re.compile(
    r"(?:[+-]?(?:\d+(?:[.,]\d+)?|\.\d+)|OK|NG|PASS|FAIL)(?![\w.,])", re.IGNORECASE
)


@dataclass
class Word:
    key: str
    text: str
    glyphs: list
    rect: pymupdf.Rect
    region_id: str
    horizontal: bool


def union(rectangles):
    box = pymupdf.Rect()
    for rect in rectangles:
        box |= pymupdf.Rect(rect)
    return box


def words_in_plan(page, plan):
    regions = [region for region in plan.regions if region.route == "native_text"]
    exact = {
        tuple(region.box.model_dump().values()): region.region_id for region in regions
    }
    images = [
        (seq, pymupdf.Rect(bounds), True)
        for seq, (kind, bounds) in enumerate(page.get_bboxlog())
        if kind == "fill-image"
    ]
    words = []
    seen = set()

    def append(glyphs, region_id, horizontal):
        if not glyphs:
            return
        text = "".join(char for char, _ in glyphs)
        rect = union(bounds for _, bounds in glyphs)
        identity = (text, tuple(rect))
        if identity not in seen:
            seen.add(identity)
            words.append(
                Word(
                    f"native-p{plan.page_number}-w{len(words) + 1}",
                    text,
                    glyphs,
                    rect,
                    region_id,
                    horizontal,
                )
            )

    for run_box, chars, span, reason, _ in traced_runs(page, images):
        displayed = display_box(page, run_box)
        if reason != "visible_text" or displayed is None:
            continue
        owner = exact.get(tuple(displayed.model_dump().values()))
        dx, dy = span["dir"]
        horizontal = dx > 0.98 and abs(dy) < 0.2
        previous_end = None
        glyphs = []
        region_id = None
        for char, _, bounds in chars:
            rect = pymupdf.Rect(bounds)
            visible = display_box(page, rect)
            current = owner
            if visible is not None and owner is None:
                x, y = (visible.x0 + visible.x1) / 2, (visible.y0 + visible.y1) / 2
                current = next(
                    (
                        r.region_id
                        for r in regions
                        if r.box.x0 <= x <= r.box.x1 and r.box.y0 <= y <= r.box.y1
                    ),
                    None,
                )
            projections = [
                point.x * dx + point.y * dy
                for point in (rect.tl, rect.tr, rect.bl, rect.br)
            ]
            separated = (
                previous_end is not None
                and min(projections) - previous_end > span["size"] * 0.22
            )
            if char.isspace() or visible is None or current != region_id or separated:
                append(glyphs, region_id, horizontal)
                glyphs = []
            if current and visible and not char.isspace():
                glyphs.append((char, rect))
            previous_end, region_id = max(projections), current
        append(glyphs, region_id, horizontal)
    return words


def text_rows(words):
    """Group horizontal words in PDF coordinates before page display rotation."""
    rows = []
    for word in sorted(
        (w for w in words if w.horizontal),
        key=lambda w: (w.rect.y0 + w.rect.y1, w.rect.x0),
    ):
        if rows:
            anchor = rows[-1][0].rect
            delta = abs((word.rect.y0 + word.rect.y1 - anchor.y0 - anchor.y1) / 2)
            if delta <= min(anchor.height, word.rect.height) * 0.5:
                rows[-1].append(word)
                continue
        rows.append([word])
    for row in rows:
        row.sort(key=lambda w: w.rect.x0)
    return rows


def candidate(page, words, text, kind, rect=None, **metadata):
    box = display_box(page, rect if rect is not None else union(w.rect for w in words))
    regions = {w.region_id for w in words}
    evidence = Evidence(
        page_number=page.number + 1,
        box=box,
        region_id=next(iter(regions)) if len(regions) == 1 else None,
    )
    return Candidate(
        raw_text=text,
        source="native_text",
        evidence=evidence,
        kind=kind,
        token_ids=[w.key for w in words] if kind != "token" else [],
        **metadata,
    )


def line_content(row):
    # A font/style change may split one printed value into adjacent text runs.
    pieces = []
    offsets = []
    previous = None
    for word in row:
        if previous and word.rect.x0 - previous.rect.x1 > 0.10 * min(
            previous.rect.height, word.rect.height
        ):
            pieces.append(" ")
            offsets.append(None)
        pieces.append(word.text)
        offsets.extend((word, rect) for _, rect in word.glyphs)
        previous = word
    return "".join(pieces), offsets


def labelled_values(page, row, fallbacks):
    line, offsets = line_content(row)
    labels = list(LABEL.finditer(line))
    for index, label in enumerate(labels):
        end = labels[index + 1].start() if index + 1 < len(labels) else len(line)
        tail = line[label.end() : end]
        separator = re.match(r"[\s:#=]*", tail).end()
        pattern = READING if label.group().lower().startswith("sample") else IDENTIFIER
        match = pattern.match(tail, separator)
        if match is None:
            if (
                ":" in tail[:separator]
                or "=" in tail[:separator]
                or re.match(r"[?\ufffd]+", tail[separator:])
            ):
                label_word = offsets[label.start()][0]
                fallbacks[label_word.key] = label_word
            continue
        left, right = label.end() + match.start(), label.end() + match.end()
        glyphs = [entry for entry in offsets[left:right] if entry]
        first_word = glyphs[0][0]
        last_label = offsets[label.end() - 1][0]
        if first_word.rect.x0 - last_label.rect.x1 > 12 * last_label.rect.height:
            continue
        value_words = list({word.key: word for word, _ in glyphs}.values())
        yield candidate(
            page,
            value_words,
            match.group(),
            "field_value",
            union(rect for _, rect in glyphs),
            label=label.group(),
            label_token_ids=list(
                dict.fromkeys(
                    entry[0].key
                    for entry in offsets[label.start() : label.end()]
                    if entry
                )
            ),
        )


def ruled_tables(page, words, required, fallbacks):
    """Use grid geometry only; all cell text comes from approved native words."""
    rotation = page.rotation
    try:
        page.set_rotation(0)
        tables = page.find_tables(strategy="lines_strict").tables
        grids = [[list(row.cells) for row in table.rows] for table in tables]
    finally:
        page.set_rotation(rotation)
    for table_no, rows in enumerate(grids, 1):
        item_column = None
        sample_columns = {}
        for r, cells in enumerate(rows):
            row_text = {}
            for c, bounds in enumerate(cells):
                if bounds is None:
                    continue
                cell = pymupdf.Rect(bounds)
                members = [w for w in words if (w.rect.tl + w.rect.br) / 2 in cell]
                if members:
                    row_text[c] = " ".join(
                        line_content(line)[0] for line in text_rows(members)
                    )
                    yield f"grid{table_no}", r, c, members
            for c, text in row_text.items():
                if re.fullmatch(r"item(?:\s+(?:no\.?|number))?", text, re.IGNORECASE):
                    item_column = c
                sample = re.fullmatch(
                    r"sample\s+(\d+)(?:\s*\([^()]+\))?", text, re.IGNORECASE
                )
                if sample:
                    sample_columns[c] = int(sample[1])
            for c, sample_index in sample_columns.items():
                if (
                    (row_text.get(item_column), sample_index) in required
                    and c not in row_text
                    and cells[c]
                ):
                    box = display_box(page, cells[c])
                    if box is not None:
                        fallbacks.append(Evidence(page_number=page.number + 1, box=box))


def unruled_tables(rows):
    """Propose borderless cells where successive rows have aligned columns."""
    runs = []
    previous = None
    for row in rows:
        cells = []
        for word in row:
            if not cells or word.rect.x0 - cells[-1][-1].rect.x1 > max(
                12, word.rect.height * 1.3
            ):
                cells.append([])
            cells[-1].append(word)
        height = row[0].rect.height
        aligned = (
            previous
            and len(previous) == len(cells)
            and (
                row[0].rect.y0 - previous[0][0].rect.y0 <= 3 * height
                and all(
                    abs(a[0].rect.x0 - b[0].rect.x0) <= height
                    for a, b in zip(cells, previous, strict=True)
                )
            )
        )
        if not aligned:
            runs.append([])
        runs[-1].append(cells)
        previous = cells
    for index, group in enumerate(runs, 1):
        if len(group[0]) < 2:
            continue
        if len(group) == 1:
            # A labelled inspection row can also stand alone.
            labels = " ".join(w.text for w in group[0][0])
            if not re.search(
                r"\bSample\s+\d+\b", labels, re.IGNORECASE
            ) or not READING.fullmatch(group[0][-1][0].text):
                continue
        for r, cells in enumerate(group):
            for c, members in enumerate(cells):
                yield f"aligned{index}", r, c, members


def extract_page(page, plan, required):
    words = words_in_plan(page, plan)
    prefix = f"native-p{plan.page_number}"
    records = {w.key: candidate(page, [w], w.text, "token") for w in words}
    rows = text_rows(words)
    missing_values = {}
    for row in rows:
        for value in labelled_values(page, row, missing_values):
            records[f"{prefix}-v{len(records) + 1}"] = value

    fallback = []
    grid_words = set()
    headers = {}

    def save_cell(table, row, col, members):
        # Preserve word order within each printed line, including mixed font sizes.
        line_words = text_rows(members)
        members = [w for line in line_words for w in line] + [
            w for w in members if not w.horizontal
        ]
        text = "\n".join(
            [line_content(line)[0] for line in line_words]
            + [w.text for w in members if not w.horizontal]
        )
        table_id = f"{prefix}-{table}"
        records[f"{table_id}-r{row}c{col}"] = candidate(
            page,
            members,
            text,
            "table_cell",
            table_id=table_id,
            row_index=row,
            column_index=col,
        )

        column = (table_id, col)
        header = LABEL.fullmatch(text.rstrip(":=").strip())
        if header:
            headers[column] = (header.group(), members)
        elif column in headers:
            label, label_words = headers[column]
            pattern = READING if label.lower().startswith("sample") else IDENTIFIER
            if pattern.fullmatch(text):
                records[f"{table_id}-r{row}c{col}-value"] = candidate(
                    page,
                    members,
                    text,
                    "field_value",
                    label=label,
                    label_token_ids=[w.key for w in label_words],
                    table_id=table_id,
                    row_index=row,
                    column_index=col,
                )
                for word in label_words:
                    missing_values.pop(word.key, None)

    for table, row, col, members in ruled_tables(page, words, required, fallback):
        save_cell(table, row, col, members)
        grid_words.update(w.key for w in members)
    remaining = [[w for w in row if w.key not in grid_words] for row in rows]
    for table, row, col, members in unruled_tables([r for r in remaining if r]):
        save_cell(table, row, col, members)

    found = {w.region_id for w in words}
    unresolved = {w.region_id for w in missing_values.values()}
    fallback.extend(
        Evidence(page_number=plan.page_number, region_id=r.region_id, box=r.box)
        for r in plan.regions
        if r.route == "native_text"
        and (r.region_id not in found or r.region_id in unresolved)
    )
    return records, fallback


def run(ctx: WorkflowContext, directory: Path):
    planned = [
        p
        for _, p in sorted(ctx.pages.items())
        if any(r.route == "native_text" for r in p.regions)
    ]
    records = {
        key: value
        for key, value in ctx.candidates.items()
        if value.source != "native_text"
    }
    fallbacks = []
    if planned:
        source = artifact_path(directory, ctx.source_ref)
        if source is None:
            raise StageError("The stored PDF for native extraction is missing.")
        required = set()
        if ctx.template.profile_ref:
            profile = artifact_path(directory, ctx.template.profile_ref)
            if profile is None:
                raise StageError("The saved mapping profile is missing.")
            try:
                fields = json.loads(profile.read_bytes())["fields"]
                required = {
                    (f["item"], f["sample_index"]) for f in fields if f["required"]
                }
            except (KeyError, TypeError, ValueError) as exc:
                raise StageError(
                    "Could not read required fields from the saved mapping profile."
                ) from exc
        try:
            with pymupdf.open(source) as document:
                if not document.is_pdf or document.needs_pass:
                    raise StageError(
                        "Native extraction requires a readable, unencrypted PDF."
                    )
                for plan in planned:
                    if plan.page_number > document.page_count:
                        raise StageError(
                            "The saved page plan refers to a missing PDF page."
                        )
                    candidates, unresolved = extract_page(
                        document[plan.page_number - 1], plan, required
                    )
                    records.update(candidates)
                    fallbacks.extend(unresolved)
        except (OSError, ValueError, RuntimeError) as exc:
            raise StageError(
                "Could not extract positioned text from the stored PDF."
            ) from exc
    ctx.candidates = records
    ctx.native_extraction = NativeExtraction(
        pages_processed=[p.page_number for p in planned], ocr_fallbacks=fallbacks
    )
