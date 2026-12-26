"""Run OCR and normalize provider output while retaining raw evidence."""
import hashlib
import json
import os
from pathlib import Path

import numpy as np

from ..schemas import BoundingBox, Candidate, Evidence, Stage, StageIssue
from ..storage import artifact_path
from . import StageError
from .alignment import project
from .preprocess import enclosing_box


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


def processed_to_original(details):
    """Build a converter from processed-image pixels to a box on the original page."""
    matrix = np.array(details["processed_to_original"], dtype=float)
    original = np.array(details["original_size"], dtype=float)

    def convert(polygon, width, height):
        points = np.array(list(zip(polygon[0::2], polygon[1::2])), dtype=float)
        box = enclosing_box(project(points, matrix), original)
        if box is None:
            raise ValueError("Box has no area on the original page")
        return box

    return convert


def normalize_azure(result, page_number=None, convert=polygon_to_box):
    """Turn an Azure Layout response into Candidate records.

    page_number: use this job page number instead of Azure's (one image per request).
    convert: turns a polygon plus Azure's page size into a BoundingBox.
    Returns (candidates, problems). Nothing is dropped silently.
    """
    analyze = result["analyzeResult"]
    sizes = {p["pageNumber"]: (p["width"], p["height"]) for p in analyze.get("pages", [])}
    candidates = {}
    problems = []

    for page in analyze.get("pages", []):
        azure_number = page["pageNumber"]
        number = page_number or azure_number
        width, height = sizes[azure_number]
        for index, word in enumerate(page.get("words", [])):
            candidate_id = f"ocr-p{number}-w{index}"
            try:
                box = convert(word["polygon"], width, height)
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
            azure_number = regions[0]["pageNumber"]
            number = page_number or azure_number
            width, height = sizes[azure_number]
            candidate_id = f"ocr-p{number}-t{t_index}-r{row}-c{column}"
            try:
                box = convert(regions[0]["polygon"], width, height)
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


def run(ctx, directory: Path, analyze=None):
    """Block 6: OCR every page that Block 5 prepared."""
    # OCR_PROVIDER picks the OCR engine: "azure" (default) or "qwen" (local Ollama).
    provider = (os.getenv("OCR_PROVIDER") or "azure").strip().lower()
    if provider not in ("azure", "qwen"):
        raise StageError("OCR_PROVIDER must be azure or qwen.")
    if analyze is None:
        if provider == "qwen":
            from ..providers.qwen_ocr import analyze_image as analyze
        else:
            from ..providers.azure import analyze_image as analyze

    # Replace this stage's previous output so a retry never leaves duplicates.
    candidates = {k: v for k, v in ctx.candidates.items() if v.source != "ocr"}
    issues = [i for i in ctx.issues if i.stage != Stage.OCR]
    raw_refs = {}

    for number, images in sorted(ctx.images.items()):
        ref = images.processed_ref or images.original_ref
        path = artifact_path(directory, ref)
        if path is None:
            raise StageError(f"The image of page {number} for OCR is missing.")
        data = path.read_bytes()

        # Same image bytes -> reuse the saved response instead of calling the provider again.
        digest = hashlib.sha256(data).hexdigest()[:16]
        # The provider is part of the name, so switching engines never reuses the other one's answer.
        name = f"p{number}-{digest}" if provider == "azure" else f"p{number}-{provider}-{digest}"
        raw_ref = f"ocr/{name}.json"
        raw_path = directory / raw_ref
        if raw_path.is_file():
            result = json.loads(raw_path.read_bytes())
        else:
            result = analyze(data)
            raw_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = raw_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(result), encoding="utf-8")
            temporary.replace(raw_path)
        raw_refs[number] = [raw_ref]

        convert = polygon_to_box
        if images.processed_ref and images.transform_ref:
            transform = artifact_path(directory, images.transform_ref)
            if transform is None:
                raise StageError(f"The saved transform for page {number} is missing.")
            convert = processed_to_original(json.loads(transform.read_bytes()))

        found, problems = normalize_azure(result, page_number=number, convert=convert)
        candidates.update(found)
        issues += [
            StageIssue(stage=Stage.OCR, code="ocr_item_skipped", message=problem)
            for problem in problems + result.get("qwenProblems", [])
        ]

    ctx.candidates = candidates
    ctx.raw_ocr_refs = raw_refs
    ctx.issues = issues