"""Settings shared by the HTTP service and RQ worker."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT_ROOT = Path(os.getenv("ARTIFACT_ROOT") or ROOT / "var/artifacts").resolve()
REDIS_URL = os.getenv("REDIS_URL") or "redis://localhost:6379/0"
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_PROFILE_BYTES = 1024 * 1024
MAX_REQUEST_BYTES = 2 * MAX_FILE_BYTES + MAX_PROFILE_BYTES + 1024 * 1024


def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        raise RuntimeError("Set DATABASE_URL or start the backend with Docker Compose.")
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url
