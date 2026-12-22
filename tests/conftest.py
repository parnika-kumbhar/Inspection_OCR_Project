"""Isolated persistence and real HTTP contracts for Block 2 regression tests."""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from inspection_ocr import worker
from inspection_ocr.api import jobs, reviews
from inspection_ocr.main import app
from inspection_ocr.models import Base

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def backend(tmp_path, monkeypatch):
    engine = create_engine("sqlite:///" + str(tmp_path / "state.sqlite"))
    Base.metadata.create_all(engine)
    for module in (jobs, reviews, worker):
        monkeypatch.setattr(module, "ARTIFACT_ROOT", tmp_path / "artifacts")
        monkeypatch.setattr(module, "session", lambda: Session(engine, expire_on_commit=False))
    # Without a lifespan context the test client leaves deliveries to the test worker.
    client = TestClient(app)
    yield client, tmp_path / "artifacts"
    client.close()
    engine.dispose()


@pytest.fixture
def upload_files():
    return {
        "report": ("report.pdf", (ROOT / "tests/fixtures/synthetic_report.pdf").read_bytes()),
        "workbook": ("template.xlsx", (ROOT / "tests/fixtures/synthetic_template.xlsx").read_bytes()),
        "profile": ("mapping.json", (ROOT / "template_profiles/example.json").read_bytes()),
    }
