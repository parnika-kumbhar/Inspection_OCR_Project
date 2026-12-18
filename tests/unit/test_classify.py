"""Classify real page content and check the durable worker handoff."""
from io import BytesIO
from uuid import uuid4

import pymupdf
import pytest
from PIL import Image

from inspection_ocr import worker
from inspection_ocr.pipeline import StageError, classify
from inspection_ocr.schemas import WorkflowContext


def context(name):
    return WorkflowContext(job_id=uuid4(), source_ref=name, template={"template_id": "t", "revision": "1"})


def raster(fmt="PNG", orientation=1):
    buffer = BytesIO()
    exif = Image.Exif()
    exif[274] = orientation
    Image.new("RGB", (80, 30), "white").save(buffer, format=fmt, exif=exif)
    return buffer.getvalue()


def test_multipage_native_mixed_scan_outlines_and_blank(tmp_path):
    source = tmp_path / "report.pdf"
    with pymupdf.open() as pdf:
        native = pdf.new_page(width=400, height=600)
        native.draw_rect((0, 0, 400, 600), color=None, fill=(1, 1, 1))
        native.draw_rect((30, 40, 300, 130))
        native.draw_line((30, 90), (300, 90))
        native.insert_text((45, 75), "0")
        mixed = pdf.new_page(width=400, height=600)
        mixed.insert_text((40, 60), "Part 123")
        mixed.insert_image((60, 200, 300, 380), stream=raster(), keep_proportion=False)
        mixed.set_rotation(90)
        scan = pdf.new_page(width=400, height=600)
        scan.insert_image(scan.rect, stream=raster(), keep_proportion=False)
        scan.insert_text((50, 70), "OCR overlay", render_mode=3)
        outlined = pdf.new_page()
        outlined.draw_polyline([(20, 70), (24, 60), (28, 70)])
        outlined.draw_bezier((32, 60), (38, 56), (42, 68), (32, 69))
        pdf.new_page()
        pdf.save(source)
    ctx = context(source.name)
    classify.run(ctx, tmp_path)
    assert [p.kind for p in ctx.pages.values()] == ["native_text", "mixed", "raster", "outlined", "unknown"]
    assert ctx.pages[1].regions[0].evidence == ["visible_text"]
    mixed = ctx.pages[2]
    assert (mixed.width, mixed.height, mixed.unit) == (600, 400, "pt")
    assert {r.route for r in mixed.regions} == {"native_text", "ocr"}
    image = next(r for r in mixed.regions if "embedded_image" in r.evidence)
    assert list(image.box.model_dump().values()) == pytest.approx([220 / 600, .15, 400 / 600, .75])
    assert [r.evidence for r in ctx.pages[3].regions] == [["embedded_image", "hidden_text"]]
    assert all(r.route == "ocr" and "vector_marks" in r.evidence for r in ctx.pages[4].regions)
    assert ctx.pages[5].regions[0].box == classify.FULL_PAGE
    saved = ctx.model_dump_json()
    classify.run(ctx, tmp_path)
    assert ctx.model_dump_json() == saved


def test_rotated_vector_near_bottom_of_unrotated_page(tmp_path):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=300, height=600)
        page.draw_polyline([(20, 450), (40, 420), (32, 440)])
        page.insert_text((50, 550), "Text")
        page.set_rotation(90)
        pdf.save(tmp_path / "rotated.pdf")
    ctx = context("rotated.pdf")
    classify.run(ctx, tmp_path)
    page = ctx.pages[1]
    assert page.kind == "mixed"
    vector = next(r for r in page.regions if "vector_marks" in r.evidence)
    assert list(vector.box.model_dump().values()) == pytest.approx([149 / 600, 19 / 300, 181 / 600, 41 / 300])


def test_unusable_and_covered_text(tmp_path):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((40, 60), "Header")
        page.insert_text((40, 100), "(cid:123)")
        page.insert_text((40, 160), "stale value")
        page.insert_image((20, 135, 160, 175), stream=raster(), keep_proportion=False)
        page.draw_polyline([(60, 200), (65, 189), (70, 200)])
        pdf.save(tmp_path / "report.pdf")
    ctx = context("report.pdf")
    classify.run(ctx, tmp_path)
    p = ctx.pages[1]
    assert p.kind == "mixed"
    assert sum(r.route == "native_text" for r in p.regions) == 1
    assert {tuple(r.evidence) for r in p.regions if r.route == "ocr"} == {
        ("embedded_image", "hidden_text"), ("unusable_text",), ("vector_marks",),
    }


@pytest.mark.parametrize(("name", "format_name", "orientation", "dimensions"), [
    ("sample.png", "PNG", 1, (80, 30)), ("sample.jpeg", "JPEG", 6, (30, 80)), ("sample.jpg", "JPEG", 1, (80, 30)),
])
def test_image_page(tmp_path, name, format_name, orientation, dimensions):
    (tmp_path / name).write_bytes(raster(format_name, orientation))
    ctx = context(name)
    classify.run(ctx, tmp_path)
    page = ctx.pages[1]
    assert (page.width, page.height) == dimensions
    assert (page.kind, page.unit) == ("raster", "px")
    assert page.regions[0].box == classify.FULL_PAGE
    assert page.regions[0].route == "ocr"


@pytest.mark.parametrize(("name", "content"), [
    ("report.jpg", raster()), ("report.pdf", b"%PDF-broken"), ("report.png", raster()[:32]),
    ("missing.pdf", None),
])
def test_invalid_input_does_not_replace_previous_plan(tmp_path, name, content):
    ctx = context("good.png")
    (tmp_path / ctx.source_ref).write_bytes(raster())
    classify.run(ctx, tmp_path)
    old_pages = ctx.pages.copy()
    ctx.source_ref = name
    if content is not None:
        (tmp_path / name).write_bytes(content)
    with pytest.raises(StageError):
        classify.run(ctx, tmp_path)
    assert ctx.pages == old_pages


@pytest.mark.parametrize(("scan", "kind", "next_stage"), [(False, "native_text", "verify_vision"),
                                                          (True, "raster", "ocr")])
def test_worker_publishes_routing_before_next_stage(backend, upload_files, scan, kind, next_stage):
    client, _ = backend
    if scan:
        upload_files["report"] = ("scan.png", raster())
    url = client.post("/jobs", files=upload_files).json()["status_url"]
    assert client.get(url + "/pages").status_code == 409
    worker.run_job(url.split("/")[-1])
    status = client.get(url).json()
    assert status["active_stage"] == next_stage
    plan = client.get(status["page_plan_url"]).json()
    assert [page["kind"] for page in plan["pages"]] == [kind]
