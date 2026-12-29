"""Render OCR pages, retain the originals, and publish traceable recognition crops."""

import hashlib
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory

import cv2
import numpy as np
import pymupdf
from PIL import Image, ImageOps

from ..schemas import BoundingBox, ImageCrop, PageImages
from ..storage import artifact_path
from . import StageError
from .alignment import align, deskew, enhance, project, warp

MAX_SIDE = 3200
FULL = BoundingBox(x0=0, y0=0, x1=1, y1=1)


def requests_by_page(ctx):
    requests = {}
    for number, plan in sorted(ctx.pages.items()):
        for region in plan.regions:
            if region.route == "ocr":
                requests.setdefault(number, []).append(
                    ("ocr_region", region.region_id, region.box)
                )
    if ctx.native_extraction:
        for item in ctx.native_extraction.ocr_fallbacks:
            requests.setdefault(item.page_number, []).append(
                ("native_fallback", item.region_id, item.box)
            )
    return requests


def original_page(document, number):
    if isinstance(document, pymupdf.Document):
        page = document[number - 1]
        scale = min(200 / 72, MAX_SIDE / max(page.rect.width, page.rect.height))
        pix = page.get_pixmap(
            matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csRGB, alpha=False
        )
        return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    document.seek(number - 1)
    upright = ImageOps.exif_transpose(document)
    if upright.has_transparency_data:
        rgba = upright.convert("RGBA")
        background = Image.new("RGB", rgba.size, "white")
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return upright.convert("RGB")


def corners(box, size):
    return (
        np.array(
            [(box.x0, box.y0), (box.x1, box.y0), (box.x1, box.y1), (box.x0, box.y1)]
        )
        * size
    )


def enclosing_box(points, size):
    normalized = points / size
    left, top = np.clip(normalized.min(axis=0), 0, 1)
    right, bottom = np.clip(normalized.max(axis=0), 0, 1)
    if left < right and top < bottom:
        return BoundingBox(x0=left, y0=top, x1=right, y1=bottom)
    return None


def crop_file(image, box, path, whole_ref):
    # Remove floating-point noise at integer boundaries before outward rounding.
    left, top, right, bottom = np.round(
        [
            box.x0 * image.width,
            box.y0 * image.height,
            box.x1 * image.width,
            box.y1 * image.height,
        ],
        9,
    )
    x = min(image.width - 1, math.floor(left))
    y = min(image.height - 1, math.floor(top))
    pixels = (x, y, max(x + 1, math.ceil(right)), max(y + 1, math.ceil(bottom)))
    if pixels == (0, 0, *image.size):
        return whole_ref
    image.crop(pixels).save(path)
    return whole_ref.rsplit("/", 1)[0] + "/" + path.name


def prepare_page(original, number, requests, layout, fields, folder, prefix):
    original.save(folder / "original.png")
    preview = original.convert("L")
    preview.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
    gray = np.asarray(preview)
    angle, rotation, size = deskew(gray)
    straight = warp(gray, rotation, size) if angle else gray
    transform = rotation @ np.diag(
        [preview.width / original.width, preview.height / original.height, 1]
    )
    alignment, reason, metrics = (
        "not_attempted",
        "No page anchors in the selected profile.",
        {},
    )
    if layout:
        registration, reason, metrics = align(straight, layout)
        if registration is None:
            alignment = "unreliable"
        else:
            alignment = "aligned"
            size = (layout["width"], layout["height"])
            transform = registration @ transform
            # Resample the grayscale working copy only once when both corrections apply.
            straight = warp(gray, registration @ rotation, size)
    enhanced, variant = enhance(straight)
    processed = Image.fromarray(enhanced)
    processed.save(folder / "processed.png")
    inverse = np.linalg.inv(transform)
    details = {
        "page_number": number,
        "coordinate_system": "displayed pixel edges, top left origin",
        "original_size": list(original.size),
        "processed_size": list(processed.size),
        "original_to_processed": transform.tolist(),
        "processed_to_original": inverse.tolist(),
        "deskew_degrees": angle,
        "variant": variant,
        "alignment": alignment,
        "reason": reason,
        **metrics,
    }
    (folder / "transform.json").write_text(
        json.dumps(details, allow_nan=False), encoding="utf-8"
    )
    result = PageImages(
        original_ref=f"{prefix}/original.png",
        processed_ref=f"{prefix}/processed.png",
        transform_ref=f"{prefix}/transform.json",
        alignment=alignment,
        alignment_reason=reason,
    )

    def save(kind, source_box, processed_box, region=None, field=None):
        index = len(result.crops) + 1
        result.crops.append(
            ImageCrop(
                kind=kind,
                source_box=source_box,
                processed_box=processed_box,
                region_id=region,
                field_id=field,
                original_ref=crop_file(
                    original,
                    source_box,
                    folder / f"crop-{index}-original.png",
                    result.original_ref,
                ),
                processed_ref=crop_file(
                    processed,
                    processed_box,
                    folder / f"crop-{index}-processed.png",
                    result.processed_ref,
                ),
            )
        )

    for kind, region_id, source_box in requests:
        mapped = enclosing_box(
            project(corners(source_box, original.size), transform), processed.size
        )
        if mapped is not None:
            save(kind, source_box, mapped, region=region_id)
        else:
            # The template canvas can omit a source margin. Retain that region for OCR.
            ref = crop_file(
                original,
                source_box,
                folder / f"crop-{len(result.crops) + 1}-original.png",
                result.original_ref,
            )
            result.crops.append(
                ImageCrop(
                    kind=kind,
                    source_box=source_box,
                    original_ref=ref,
                    region_id=region_id,
                )
            )
    for field in fields:
        if alignment != "aligned":
            result.unresolved_fields[field["id"]] = reason
            continue
        roi = BoundingBox.model_validate(field["source_roi"]["box"])
        polygon = project(corners(roi, processed.size), inverse)
        if (polygon < -0.01).any() or (polygon > np.array(original.size) + 0.01).any():
            result.unresolved_fields[field["id"]] = (
                "The aligned cell extends outside the source page."
            )
            continue
        source_box = enclosing_box(polygon, original.size)
        if source_box is not None:
            save("template_cell", source_box, roi, field=field["id"])
    return result


def run(ctx, directory: Path):
    requested = requests_by_page(ctx)
    if not requested:
        ctx.images = {}
        return
    source = artifact_path(directory, ctx.source_ref)
    if source is None:
        raise StageError("The stored report for preprocessing is missing.")
    profile = {}
    if ctx.template.profile_ref:
        path = artifact_path(directory, ctx.template.profile_ref)
        if path is None:
            raise StageError("The saved alignment profile is missing.")
        profile = json.loads(path.read_bytes())
    layouts = {p["page_number"]: p for p in profile.get("alignment_pages", [])}
    with source.open("rb") as stream:
        fingerprint = hashlib.file_digest(stream, "sha256")
    fingerprint.update(
        json.dumps(
            [
                "preprocess-v1",
                profile,
                {
                    n: [(k, ident, box.model_dump()) for k, ident, box in items]
                    for n, items in requested.items()
                },
            ],
            sort_keys=True,
        ).encode()
    )
    relative = f"preprocess/{fingerprint.hexdigest()}"
    target = directory / relative
    if target.is_dir():
        manifest = json.loads((target / "manifest.json").read_bytes())
        ctx.images = {
            int(n): PageImages.model_validate(data) for n, data in manifest.items()
        }
        return
    target.parent.mkdir(exist_ok=True)
    try:
        with TemporaryDirectory(dir=target.parent) as temp:
            staged = Path(temp) / "pages"
            staged.mkdir()
            images = {}
            opener = pymupdf.open if source.suffix.lower() == ".pdf" else Image.open
            with opener(source) as document:
                for n, requests in requested.items():
                    folder = staged / f"p{n}"
                    folder.mkdir()
                    fields = [
                        f
                        for f in profile.get("fields", [])
                        if f.get("source_roi", {}).get("page_number") == n
                    ]
                    with original_page(document, n) as original:
                        images[n] = prepare_page(
                            original,
                            n,
                            requests,
                            layouts.get(n),
                            fields,
                            folder,
                            f"{relative}/p{n}",
                        )
            (staged / "manifest.json").write_text(
                json.dumps({n: v.model_dump() for n, v in images.items()}),
                encoding="utf-8",
            )
            staged.rename(target)
    except (OSError, EOFError, ValueError, RuntimeError, IndexError, cv2.error) as exc:
        raise StageError(
            "Could not render or preprocess the stored report. See worker logs."
        ) from exc
    ctx.images = images
