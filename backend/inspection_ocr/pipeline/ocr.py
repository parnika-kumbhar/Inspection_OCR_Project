"""Run OCR and normalize provider output while retaining raw evidence."""
from inspection_ocr.schemas import BoundingBox, Candidate, Evidence


def polygon_to_box(polygon, width, height):
    """Azure polygon (x1, y1, x2, y2, ...) -> BoundingBox with values from 0 to 1."""
    xs = polygon[0::2]
    ys = polygon[1::2]

    def clamp(value):
        return min(max(value, 0.0), 1.0)

    return BoundingBox(
        x0=clamp(min(xs) / width), y0=clamp(min(ys) / height),
        x1=clamp(max(xs) / width), y1=clamp(max(ys) / height),
    )


def normalize_azure(result):
    """Turn a saved Azure Layout response into Candidate records.

    Returns (candidates, problems). Problems lists items that could not be used,
    so nothing is dropped silently.
    """
    analyze = result["analyzeResult"]
    sizes = {p["pageNumber"]: (p["width"], p["height"]) for p in analyze.get("pages", [])}
    candidates = {}
    problems = []

    for page in analyze.get("pages", []):
        number = page["pageNumber"]
        width, height = sizes[number]
        for index, word in enumerate(page.get("words", [])):
            candidate_id = f"ocr-p{number}-w{index}"
            try:
                box = polygon_to_box(word["polygon"], width, height)
            except ValueError:
                problems.append(f"{candidate_id}: unusable word box")
                continue
            candidates[candidate_id] = Candidate(
                raw_text=word["content"],
                source="ocr",
                confidence=word.get("confidence"),
                evidence=Evidence(page_number=number, box=box),
                kind="token",
            )

    for t_index, table in enumerate(analyze.get("tables", [])):
        for cell in table.get("cells", []):
            row, column = cell["rowIndex"], cell["columnIndex"]
            regions = cell.get("boundingRegions") or []
            if not regions:
                problems.append(f"table {t_index} r{row} c{column}: no position")
                continue
            number = regions[0]["pageNumber"]
            width, height = sizes[number]
            candidate_id = f"ocr-p{number}-t{t_index}-r{row}-c{column}"
            try:
                box = polygon_to_box(regions[0]["polygon"], width, height)
            except ValueError:
                problems.append(f"{candidate_id}: unusable cell box")
                continue
            candidates[candidate_id] = Candidate(
                raw_text=cell.get("content", ""),
                source="ocr",
                confidence=None,  # table cells carry no confidence here
                evidence=Evidence(page_number=number, box=box),
                kind="table_cell",
                table_id=f"t{t_index}",
                row_index=row,
                column_index=column,
            )

    return candidates, problems