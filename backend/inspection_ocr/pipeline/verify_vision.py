"""Ask an independent vision model to read each mapped cell from its original crop."""
import hashlib
import io
import json
import math
import re
from pathlib import Path
from typing import Literal

from PIL import Image
from pydantic import BaseModel, ConfigDict, model_validator

from ..schemas import PageImages, Stage, StageIssue, VisionReading
from ..storage import artifact_path

PROVIDER = "groq"
PROMPT_VERSION = "v1"

KINDS = {
    "decimal": (
        "a measurement written as a decimal number. A raised or low dot between digits "
        "is a decimal point: write it as '.'. Keep every digit, including trailing zeros "
        "(for example 10.10)."
    ),
    "identifier": "an identifier made of letters and digits. Keep leading zeros and the exact characters.",
    "status": "a short status word such as OK or NG, or a dash when not applicable. Copy exactly what is written.",
    "text": "short text. Copy it exactly.",
}


def build_prompt(field_id, kind):
    # The OCR reading and the tolerance limits are deliberately left out, so the
    # model reads the image on its own and is not pulled toward an expected value.
    return (
        "You are reading one cell cropped from a manufacturing inspection report.\n"
        f"Field ID: {field_id}\n"
        f"Expected content: {KINDS[kind]}\n\n"
        "Reply with JSON only, with no other text:\n"
        '{"field_id": "<the field ID above>", "state": "read" or "blank" or "unclear", '
        '"text": "<the exact characters>" or null}\n\n'
        "Rules:\n"
        '- "read": you can see the content. Put it in text exactly as written.\n'
        '- "blank": the cell has no writing at all. text must be null.\n'
        '- "unclear": there is writing but you cannot read it with confidence '
        "(smudged, cut off, or you cannot tell whether a decimal point is present). "
        "text must be null.\n"
        "- Never guess, correct, round or complete a value. Do not add or remove digits."
    )


class VisionAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str
    state: Literal["read", "blank", "unclear"]
    text: str | None = None

    @model_validator(mode="after")
    def check_text(self):
        if self.state == "read":
            if self.text is None or not self.text.strip():
                raise ValueError("A reading needs text")
            self.text = self.text.strip()
        elif self.text not in (None, ""):
            raise ValueError("Blank and unclear answers must not contain text")
        else:
            self.text = None
        return self


def interpret(content, field_id):
    """Return (state, text, problem). problem is None when the answer is valid."""
    text = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end < start:
        return "unclear", None, "The model did not return a JSON answer."
    try:
        answer = VisionAnswer.model_validate_json(text[start:end + 1])
    except ValueError:
        return "unclear", None, "The model's answer did not match the expected format."
    if answer.field_id != field_id:
        return "unclear", None, f"The model answered for a different field ({answer.field_id})."
    return answer.state, answer.text, None


def safe_name(field_id):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", field_id)[:80]


def prepare_crop(ctx, directory, field_id, field):
    """Return (crop_ref, png_bytes) of the cell from the original page, or None."""
    evidence = field.evidence
    if evidence is None:
        return None
    if evidence.crop_ref:
        path = artifact_path(directory, evidence.crop_ref)
        if path is not None:
            return evidence.crop_ref, path.read_bytes()
    images = ctx.images.get(evidence.page_number)
    source = artifact_path(directory, images.original_ref) if images else None
    if source is None:
        # A selectable PDF normally skips preprocessing entirely. Render the
        # original page on demand so native extraction gets independent evidence.
        report = artifact_path(directory, ctx.source_ref)
        if report is None or report.suffix.lower() != ".pdf":
            return None
        try:
            import pymupdf
            from .preprocess import original_page
            ref = f"vision/native-p{evidence.page_number}.png"
            target = directory / ref
            if not target.is_file():
                with pymupdf.open(report) as document, original_page(document, evidence.page_number) as page:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    temporary = target.with_suffix(".tmp.png")
                    page.save(temporary, "PNG")
                    temporary.replace(target)
            ctx.images[evidence.page_number] = PageImages(original_ref=ref, alignment="not_attempted")
            source = target
        except (OSError, ValueError, RuntimeError, IndexError):
            return None
    try:
        with Image.open(source) as page:
            page = page.convert("RGB")
            width, height = page.size
            box = evidence.box
            left = min(width - 1, math.floor(round(box.x0 * width, 6)))
            top = min(height - 1, math.floor(round(box.y0 * height, 6)))
            right = min(width, max(left + 1, math.ceil(round(box.x1 * width, 6))))
            bottom = min(height, max(top + 1, math.ceil(round(box.y1 * height, 6))))
            buffer = io.BytesIO()
            page.crop((left, top, right, bottom)).save(buffer, "PNG")
    except (OSError, ValueError):
        return None
    data = buffer.getvalue()
    ref = f"vision/{safe_name(field_id)}-{hashlib.sha256(data).hexdigest()[:10]}.png"
    target = directory / ref
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return ref, data


def saved_answer(directory, field_id, kind, data, ask):
    """Return the model's raw answer, reusing the one saved for this exact crop."""
    key = hashlib.sha256(data + kind.encode() + PROMPT_VERSION.encode()).hexdigest()[:10]
    path = directory / "vision" / f"{safe_name(field_id)}-{key}.json"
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
    """Block 8: an independent reading of every mapped cell."""
    if read is None:
        from ..providers.groq import read_image as read

    # This stage owns vision_readings and its own issues, so a retry replaces them.
    issues = [i for i in ctx.issues if i.stage != Stage.VERIFY_VISION]
    readings = {}
    for field_id, field in ctx.fields.items():
        if field.mapping_status != "mapped":
            continue
        crop = prepare_crop(ctx, directory, field_id, field)
        if crop is None:
            issues.append(StageIssue(
                stage=Stage.VERIFY_VISION, code="vision_no_crop", field_id=field_id,
                message=f"No image of the cell for {field_id} could be prepared.",
            ))
            continue
        crop_ref, data = crop
        model, content = saved_answer(directory, field_id, field.field_kind, data, read)
        state, text, problem = interpret(content, field_id)
        if problem:
            issues.append(StageIssue(
                stage=Stage.VERIFY_VISION, code="vision_invalid_answer",
                field_id=field_id, message=problem,
            ))
        readings[field_id] = VisionReading(
            provider=PROVIDER, model=model, state=state, raw_text=text, crop_ref=crop_ref,
        )
    ctx.vision_readings = readings
    ctx.issues = issues