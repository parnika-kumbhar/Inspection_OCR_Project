"""Request a second vision reading for unresolved fields and record its proposal."""
import hashlib
import json
from pathlib import Path

from ..schemas import Stage, StageIssue, VisionReading
from ..storage import artifact_path
from .verify_vision import (
    PROMPT_VERSION,
    build_prompt,
    interpret,
    prepare_crop,
    safe_name,
)

PROVIDER = "qwen"


def crop_for(ctx, directory, field_id, field):
    """Return (crop_ref, png_bytes) of the same cell Block 8 read, or None."""
    # Reuse Block 8's crop so both models look at exactly the same picture.
    groq = ctx.vision_readings.get(field_id)
    if groq is not None:
        path = artifact_path(directory, groq.crop_ref)
        if path is not None:
            return groq.crop_ref, path.read_bytes()
    # Block 8 made no crop for this field: cut one from the original page.
    return prepare_crop(ctx, directory, field_id, field)


def saved_answer(directory, field_id, kind, data, ask):
    """Return Qwen's raw answer, reusing the one saved for this exact crop."""
    # Saved under fallback/, not vision/, so a retry never mistakes Groq's answer for Qwen's.
    key = hashlib.sha256(data + kind.encode() + PROMPT_VERSION.encode()).hexdigest()[:10]
    path = directory / "fallback" / f"{safe_name(field_id)}-{key}.json"
    if path.is_file():
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            return saved["model"], saved["content"]
        except (ValueError, KeyError, TypeError):
            pass
    model, content = ask(data, build_prompt(field_id, kind))
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps({"model": model, "content": content}), encoding="utf-8")
    temporary.replace(path)
    return model, content


def run(ctx, directory: Path, read=None):
    """Block 10: a second, independent reading of every field that needs review."""
    if read is None:
        from ..providers.qwen import read_image as read

    # This stage owns fallback_readings and its own issues, so a retry replaces them.
    issues = [i for i in ctx.issues if i.stage != Stage.FALLBACK]
    proposals = {}
    for field_id, field in ctx.fields.items():
        # Only fields Block 9 could not verify; verified fields are already settled.
        result = ctx.verification.get(field_id)
        if result is None or result.status != "needs_review":
            continue
        crop = crop_for(ctx, directory, field_id, field)
        if crop is None:
            issues.append(StageIssue(
                stage=Stage.FALLBACK, code="fallback_no_crop", field_id=field_id,
                message=f"No image of the cell for {field_id} could be prepared.",
            ))
            continue
        crop_ref, data = crop
        # Same prompt as Block 8: no OCR text, no Groq text and no limits, so Qwen reads on its own.
        model, content = saved_answer(directory, field_id, field.field_kind, data, read)
        state, text, problem = interpret(content, field_id)
        if problem:
            issues.append(StageIssue(
                stage=Stage.FALLBACK, code="fallback_invalid_answer",
                field_id=field_id, message=problem,
            ))
        proposals[field_id] = VisionReading(
            provider=PROVIDER, model=model, state=state, raw_text=text, crop_ref=crop_ref,
        )
    # A proposal for the reviewer only: verification, final values and status are left alone.
    ctx.fallback_readings = proposals
    ctx.issues = issues