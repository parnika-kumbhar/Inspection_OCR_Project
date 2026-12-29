"""Block 5 geometry, artifact publication, and worker handoff."""

import json
from io import BytesIO
from uuid import uuid4

import cv2
import numpy as np
import pymupdf
import pytest
from PIL import Image, ImageOps

from inspection_ocr import worker
from inspection_ocr.pipeline import StageError, classify, preprocess
from inspection_ocr.pipeline.alignment import align, project
from inspection_ocr.schemas import (
    BoundingBox,
    Evidence,
    NativeExtraction,
    WorkflowContext,
)


def grid():
    image = np.full((600, 600), 240, dtype=np.uint8)
    for v in (90, 300, 510):
        cv2.line(image, (70, v), (530, v), 60, 3)
        cv2.line(image, (v, 70), (v, 530), 60, 3)
    cv2.putText(image, "104.35", (320, 385), cv2.FONT_HERSHEY_SIMPLEX, 0.9, 85, 2)
    return image


def known_layout(upload_files):
    profile = json.loads(upload_files["profile"][1])
    profile["alignment_pages"] = [
        {
            "page_number": 1,
            "width": 600,
            "height": 600,
            "anchors": [
                [x / 600, y / 600] for y in (90, 300, 510) for x in (90, 300, 510)
            ],
        }
    ]
    profile["fields"][0]["source_roi"] = {
        "page_number": 1,
        "box": {"x0": 0.52, "y0": 0.56, "x1": 0.82, "y1": 0.68},
    }
    upload_files["profile"] = ("profile.json", json.dumps(profile).encode())
    return profile


def submit(client, upload_files, image):
    stream = BytesIO()
    Image.fromarray(image).save(stream, format="PNG")
    upload_files["report"] = ("report.png", stream.getvalue())
    result = client.post("/jobs", files=upload_files)
    assert result.status_code == 202, result.text
    url = result.json()["status_url"]
    assert client.get(url + "/preprocessing").status_code == 409
    worker.run_job(result.json()["job_id"])
    state = client.get(url).json()
    assert state["active_stage"] == "ocr", state
    return client.get(state["preprocessing_url"]).json()["pages"][0]


def test_perspective_alignment_and_cell_download(backend, upload_files):
    client, _ = backend
    known_layout(upload_files)
    ideal = np.float32([[0, 0], [600, 0], [600, 600], [0, 600]])
    photographed = np.float32([[18, 16], [575, 10], [595, 582], [12, 575]])
    perspective = cv2.getPerspectiveTransform(ideal, photographed)
    source = cv2.warpPerspective(grid(), perspective, (600, 600), borderValue=255)
    page = submit(client, upload_files, source)
    assert page["alignment"] == "aligned" and page["unresolved_fields"] == {}
    original = Image.open(BytesIO(client.get(page["original_url"]).content))
    np.testing.assert_array_equal(np.array(original.convert("L")), source)
    transform = client.get(page["transform_url"]).json()
    forward, inverse = map(
        np.array,
        [transform["original_to_processed"], transform["processed_to_original"]],
    )
    points = [[321, 340], [455, 390]]
    np.testing.assert_allclose(project(points, forward @ perspective), points, atol=1.5)
    np.testing.assert_allclose(inverse @ forward, np.eye(3), atol=1e-8)
    cell = next(c for c in page["crops"] if c["kind"] == "template_cell")
    assert (
        cell["field_id"] == "item-7-sample-1"
        and cell["source_box"] != cell["processed_box"]
    )
    with Image.open(BytesIO(client.get(cell["processed_url"]).content)) as cropped:
        assert cropped.size == (180, 72) and np.array(cropped).min() < 130
    assert (
        client.get(
            page["original_url"].replace("original.png", "profile.json")
        ).status_code
        == 404
    )


def test_low_quality_retains_region_and_flags_field(backend, upload_files):
    client, _ = backend
    known_layout(upload_files)
    page = submit(client, upload_files, np.full((150, 200), 255, dtype=np.uint8))
    assert page["alignment"] == "unreliable"
    assert page["unresolved_fields"]["item-7-sample-1"]
    assert [c["kind"] for c in page["crops"]] == ["ocr_region"]
    assert client.get(page["crops"][0]["original_url"]).status_code == 200


def test_invalid_source_roi_rejected(backend, upload_files):
    profile = known_layout(upload_files)
    profile["fields"][0]["source_roi"]["box"]["x0"] = 0.99
    upload_files["profile"] = ("bad.json", json.dumps(profile).encode())
    result = backend[0].post("/jobs", files=upload_files)
    assert result.status_code == 422
    assert result.json()["detail"][0]["loc"][-1] == "profile"


def job(source):
    return WorkflowContext(
        job_id=uuid4(),
        source_ref=source,
        template={"template_id": "test", "revision": "1"},
    )


def test_deskew_and_contrast_preserve_original(tmp_path):
    image = np.full((400, 600), 215, np.uint8)
    for y in (90, 150, 210, 270):
        cv2.line(image, (40, y), (550, y), 115, 3)
    tilted = cv2.warpAffine(
        image, cv2.getRotationMatrix2D((300, 200), -5, 1), (600, 400), borderValue=215
    )
    Image.fromarray(tilted).save(tmp_path / "report.png")
    ctx = job("report.png")
    classify.run(ctx, tmp_path)
    preprocess.run(ctx, tmp_path)
    result = ctx.images[1]
    assert result.alignment == "not_attempted"
    metadata = json.loads((tmp_path / result.transform_ref).read_bytes())
    assert metadata["deskew_degrees"] == pytest.approx(5, abs=0.8)
    assert metadata["variant"] == "local_contrast"
    snapshot = ctx.model_dump_json()
    preprocess.run(ctx, tmp_path)
    assert ctx.model_dump_json() == snapshot
    with Image.open(tmp_path / result.original_ref) as original:
        np.testing.assert_array_equal(np.array(original.convert("L")), tilted)


def test_rotated_pdf_region_and_native_fallback(tmp_path):
    stream = BytesIO()
    Image.new("RGB", (80, 60), (200, 40, 30)).save(stream, "PNG")
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((60, 60), "Native only")
        page = pdf.new_page(width=300, height=500)
        page.insert_text((20, 40), "Part:")
        page.insert_image(
            (30, 100, 200, 300), stream=stream.getvalue(), keep_proportion=False
        )
        page.set_rotation(90)
        pdf.save(tmp_path / "report.pdf")
    ctx = job("report.pdf")
    classify.run(ctx, tmp_path)
    fallback = next(r for r in ctx.pages[2].regions if r.route == "native_text")
    ctx.native_extraction = NativeExtraction(
        pages_processed=[1, 2],
        ocr_fallbacks=[
            Evidence(page_number=2, region_id=fallback.region_id, box=fallback.box)
        ],
    )
    preprocess.run(ctx, tmp_path)
    assert set(ctx.images) == {2}
    output = ctx.images[2]
    assert [c.kind for c in output.crops] == ["ocr_region", "native_fallback"]
    assert output.crops[1].source_box == fallback.box
    with Image.open(tmp_path / output.crops[0].original_ref) as crop:
        assert crop.getpixel((crop.width // 2, crop.height // 2)) == (200, 40, 30)
    with Image.open(tmp_path / output.original_ref) as rendered:
        assert rendered.width > rendered.height


def test_jpeg_orientation_and_failure_preserve_checkpoint(tmp_path):
    source = Image.new("RGB", (60, 30), "white")
    source.paste("red", (0, 0, 20, 10))
    exif = Image.Exif()
    exif[274] = 6
    source.save(tmp_path / "report.jpg", exif=exif)
    ctx = job("report.jpg")
    classify.run(ctx, tmp_path)
    preprocess.run(ctx, tmp_path)
    with (
        Image.open(tmp_path / "report.jpg") as raw,
        Image.open(tmp_path / ctx.images[1].original_ref) as upright,
    ):
        assert upright.size == (30, 60)
        np.testing.assert_array_equal(
            np.array(ImageOps.exif_transpose(raw)), np.array(upright)
        )
    prior = ctx.images.copy()
    ctx.native_extraction = NativeExtraction(
        pages_processed=[2],
        ocr_fallbacks=[
            Evidence(page_number=2, box=BoundingBox(x0=0, y0=0, x1=1, y1=1))
        ],
    )
    with pytest.raises(StageError):
        preprocess.run(ctx, tmp_path)
    assert ctx.images == prior
    assert len(list((tmp_path / "preprocess").iterdir())) == 1


def test_sideways_scan_with_asymmetric_template():
    width, height = 700, 440
    gray = np.full((height, width), 245, np.uint8)
    xs, ys = (75, 325, 570), (60, 200, 315)
    for x in xs:
        cv2.line(gray, (x, 30), (x, 350), 40, 3)
    for y in ys:
        cv2.line(gray, (45, y), (600, y), 40, 3)
    layout = {
        "anchors": [[x / width, y / height] for x in xs for y in ys],
        "width": width,
        "height": height,
    }
    rotated = cv2.rotate(gray, cv2.ROTATE_90_CLOCKWISE)
    matrix, reason, info = align(rotated, layout)
    assert matrix is not None, reason
    assert info["template_rotation_ccw_degrees"] == 90
    np.testing.assert_allclose(
        project([[height - 90, 150]], matrix), [[150, 90]], atol=1.5
    )
