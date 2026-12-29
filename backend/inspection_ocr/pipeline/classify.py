"""Plan native extraction and OCR in normalized, displayed-page coordinates."""
import math
import unicodedata
from pathlib import Path

import pymupdf
from PIL import Image

from ..schemas import BoundingBox, PagePlan, PageRegion, WorkflowContext
from ..storage import artifact_path
from . import StageError

SIGNATURES = {
    ".pdf": b"%PDF-", ".png": b"\x89PNG\r\n\x1a\n", ".jpg": b"\xff\xd8\xff", ".jpeg": b"\xff\xd8\xff",
}
FULL_PAGE = BoundingBox(x0=0, y0=0, x1=1, y1=1)


def display_box(page, rect):
    bounds = page.rect
    clipped = (pymupdf.Rect(rect) * page.rotation_matrix) & bounds
    if clipped.is_empty or not all(map(math.isfinite, clipped)):
        return None
    return BoundingBox(x0=clipped.x0 / bounds.width, y0=clipped.y0 / bounds.height,
                       x1=clipped.x1 / bounds.width, y1=clipped.y1 / bounds.height)


def text_runs(span):
    """A PDF paint operation may span multiple lines or distant table cells."""
    dx, dy = span["dir"]
    size = max(1, span["size"])
    box = pymupdf.Rect()
    chars = []
    previous = None
    for code, glyph, origin, bounds in span["chars"]:
        if previous is not None:
            x, y = origin[0] - previous[0], origin[1] - previous[1]
            if abs(x * dy - y * dx) > size / 2 or abs(x * dx + y * dy) > 2 * size:
                yield box, chars
                box, chars = pymupdf.Rect(), []
        chars.append((chr(code), glyph, bounds))
        box |= pymupdf.Rect(bounds)
        previous = origin
    if chars:
        yield box, chars


def usable_text(chars):
    visible = [(char, glyph) for char, glyph, _ in chars if not char.isspace()]
    if not visible:
        return False
    text = "".join(char for char, _ in visible)
    if "(cid:" in text.lower() or (len(text) > 2 and set(text) <= {"?", "!"}):
        return False
    return all(
        char != "\ufffd" and not unicodedata.category(char).startswith("C") and glyph != 0
        for char, glyph in visible
    )


def vector_boxes(page):
    candidates = []
    for path in page.get_drawings():
        rect = path["rect"]
        items = path["items"]
        # Long straight rules and unfilled rectangular frames are typical table furniture.
        if all(item[0] == "re" and item[1].width >= 36 and item[1].height >= 12 for item in items):
            continue
        if max(rect.width, rect.height) > 24 and min(rect.width, rect.height) < 0.5:
            continue
        # Some PDF writers combine all grid lines into a single stroked path.
        if path["type"] == "s" and all(
            item[0] == "l" and (item[1].x == item[2].x or item[1].y == item[2].y)
            and abs(item[2] - item[1]) > 24 for item in items
        ):
            continue
        # Padding retains hairline strokes and punctuation in the recognition crop.
        candidates.append({**path, "rect": rect + (-1, -1, 1, 1)})
    if candidates:
        # Drawing coordinates precede /Rotate; the default cluster clip uses the displayed page.
        clip = page.rect * page.derotation_matrix
        yield from page.cluster_drawings(clip=clip, drawings=candidates, final_filter=False)


def traced_runs(page, images):
    """Share the same paint-order and Unicode checks with native extraction."""
    for span in page.get_texttrace():
        for box, chars in text_runs(span):
            if not any(not char.isspace() for char, _, _ in chars):
                continue
            hidden = span["type"] == 3 or span["opacity"] <= 0
            cover = next((region for seq, image, region in images if image.contains(box)
                          and (hidden or seq > span["seqno"])), None)
            if cover is not None or hidden or any(
                seq > span["seqno"] and image.intersects(box) for seq, image, _ in images
            ):
                reason = "hidden_text"
            else:
                reason = "visible_text" if usable_text(chars) else "unusable_text"
            yield box, chars, span, reason, cover


def pdf_page(page):
    number = page.number + 1
    regions = []
    seen = {}
    evidence = set()

    def add(rect, reason):
        box = display_box(page, rect)
        if box is None:
            return
        route = "native_text" if reason == "visible_text" else "ocr"
        key = (route, box.x0, box.y0, box.x1, box.y1)
        evidence.add(reason)
        region = seen.get(key)
        if region is None:
            region = PageRegion(region_id=f"p{number}-r{len(regions) + 1}", box=box, route=route, evidence=[reason])
            seen[key] = region
            regions.append(region)
        elif reason not in region.evidence:
            region.evidence.append(reason)
        return region

    images = []
    for index, (kind, rect) in enumerate(page.get_bboxlog()):
        if kind == "fill-image":
            region = add(rect, "embedded_image")
            if region:
                images.append((index, pymupdf.Rect(rect), region))

    for box, _, _, reason, cover in traced_runs(page, images):
        if cover is not None:
            if "hidden_text" not in cover.evidence:
                cover.evidence.append("hidden_text")
        else:
            add(box, reason)

    for rect in vector_boxes(page):
        add(rect, "vector_marks")

    if not regions:
        regions.append(PageRegion(region_id=f"p{number}-r1", box=FULL_PAGE, route="ocr", evidence=["no_usable_evidence"]))

    families = evidence & {"visible_text", "embedded_image", "vector_marks"}
    if len(families) > 1 or ("visible_text" in families and any(r.route == "ocr" for r in regions)):
        kind = "mixed"
    elif "visible_text" in families:
        kind = "native_text"
    elif "embedded_image" in families:
        kind = "raster"
    elif "vector_marks" in families:
        kind = "outlined"
    else:
        kind = "unknown"
    return PagePlan(page_number=number, width=page.rect.width, height=page.rect.height,
                    unit="pt", kind=kind, regions=regions)


def image_pages(source):
    expected = "PNG" if source.suffix.lower() == ".png" else "JPEG"
    with Image.open(source, formats=[expected]) as image:
        image.verify()
    plans = {}
    with Image.open(source, formats=[expected]) as image:
        for index in range(getattr(image, "n_frames", 1)):
            image.seek(index)
            image.load()
            width, height = image.size
            if image.getexif().get(274) in (5, 6, 7, 8):
                width, height = height, width
            number = index + 1
            region = PageRegion(region_id=f"p{number}-r1", route="ocr", box=FULL_PAGE, evidence=["raster_image"])
            plans[number] = PagePlan(page_number=number, width=width, height=height, unit="px",
                                     kind="raster", regions=[region])
    return plans


def run(ctx: WorkflowContext, directory: Path):
    source = artifact_path(directory, ctx.source_ref)
    if source is None:
        raise StageError("Stored inspection report is missing.")
    signature = SIGNATURES.get(source.suffix.lower())
    with source.open("rb") as stream:
        if not signature or not stream.read(8).startswith(signature):
            raise StageError("Report signature does not match its declared file format.")
    try:
        if signature == SIGNATURES[".pdf"]:
            with pymupdf.open(source) as document:
                if not document.is_pdf or document.needs_pass or not document.page_count:
                    raise StageError("A readable, unencrypted PDF with at least one page is required.")
                plans = {page.number + 1: pdf_page(page) for page in document}
        else:
            plans = image_pages(source)
    except (OSError, ValueError, RuntimeError, SyntaxError, Image.DecompressionBombError) as exc:
        raise StageError("Could not read page content from the stored report.") from exc
    ctx.pages = plans
