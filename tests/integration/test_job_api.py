"""The portal's two submission paths share durable private inputs and status."""
from io import BytesIO

import pytest
from PIL import Image

from inspection_ocr.api import jobs
from inspection_ocr.models import Job


def test_uploaded_layout(backend, upload_files):
    client, root = backend
    response = client.post("/jobs", files=upload_files, data={"requested_exports": "google_sheets"})
    assert response.status_code == 202
    job_id = response.json()["job_id"]
    assert client.get(response.json()["status_url"]).json()["status"] == "queued"
    with jobs.session() as db:
        ctx = db.get(Job, job_id).context
    assert ctx["requested_exports"] == ["google_sheets"]
    assert ctx["template"]["revision"] == "demo-1"
    assert ctx["part_number"] == "EXAMPLE-001"
    assert (root / job_id / ctx["source_ref"]).read_bytes() == upload_files["report"][1]
    assert (root / job_id / ctx["template"]["workbook_ref"]).read_bytes() == upload_files["workbook"][1]
    assert (root / job_id / ctx["template"]["profile_ref"]).read_bytes() == upload_files["profile"][1]
    assert client.get(f"/{job_id}/report.pdf").status_code == 404
    assert client.post(f"/jobs/{job_id}/retry").status_code == 409
    assert client.get(f"/jobs/{job_id}/artifacts/xlsx/report").status_code == 404


@pytest.mark.parametrize("fmt,suffix", [("PNG", "png"), ("JPEG", "jpg")])
def test_registered_template(backend, fmt, suffix):
    client, root = backend
    profile = client.get("/template-profiles").json()[0]
    image = BytesIO()
    Image.new("RGB", (8, 8)).save(image, format=fmt)
    data = {"template_id": profile["template_id"], "revision": profile["revision"]}
    response = client.post("/jobs", files={"report": ("../image." + suffix, image.getvalue())}, data=data)
    assert response.status_code == 202
    folder = root / response.json()["job_id"]
    assert {p.name for p in folder.iterdir()} == {"report." + suffix, "profile.json", "workbook.xlsx"}


@pytest.mark.parametrize("field,update", [
    ("report", ("report.png", b"wrong")), ("report", ("report.pdf", b"")),
    ("workbook", ("bad.xlsx", b"wrong")), ("profile", ("bad.json", b"{")),
    ("profile", ("empty.json", b"{}")), ("profile", None),
])
def test_rejected_files_are_cleaned_up(backend, upload_files, field, update):
    client, root = backend
    if update is None:
        del upload_files[field]
    else:
        upload_files[field] = update
    response = client.post("/jobs", files=upload_files)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", field]
    assert list(root.iterdir()) == []


def test_mismatch_unknown_pair_and_limits(backend, upload_files, monkeypatch):
    client, root = backend
    for field, data in [("revision", {"revision": "wrong"}), ("part_number", {"part_number": "wrong"}),
                        ("template_id", {"template_id": "example-inspection"})]:
        response = client.post("/jobs", files=upload_files, data=data)
        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"][-1] == field
    response = client.post("/jobs", files={"report": upload_files["report"]},
                           data={"template_id": "unknown", "revision": "1"})
    assert response.status_code == 422
    monkeypatch.setattr(jobs, "MAX_FILE_BYTES", 16)
    assert client.post("/jobs", files=upload_files).status_code == 413
    assert list(root.iterdir()) == []
