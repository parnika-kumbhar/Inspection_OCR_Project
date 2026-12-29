"""Serve the Block 1 portal locally with simulated job receipts."""

import argparse
import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[1]


class PreviewHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "frontend"), **kwargs)

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/template-profiles":
            self.send_json(200, [self.server.profile])
        elif self.path.startswith("/jobs/"):
            if self.path.removeprefix("/jobs/") in self.server.job_ids:
                self.send_json(200, {"status": "queued"})
            else:
                self.send_json(404, {"detail": "Unknown preview job."})
        else:
            super().do_GET()

    def do_POST(self):
        if self.path != "/jobs":
            self.send_json(404, {"detail": "Unknown preview endpoint."})
            return
        if self.headers.get_content_type() != "multipart/form-data":
            self.send_json(415, {"detail": "Submit the multipart upload form."})
            return
        try:
            remaining = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            remaining = 0
        if remaining <= 0:
            self.send_json(400, {"detail": "Upload body is missing."})
            return
        # Consume the upload without storing the files or running the OCR pipeline.
        while remaining:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                return
            remaining -= len(chunk)
        job_id = "demo-" + str(uuid4())
        self.server.job_ids.add(job_id)
        self.send_json(201, {"job_id": job_id})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0, help="Port to serve on (default: an available port)")
    args = parser.parse_args()
    profile = json.loads((ROOT / "template_profiles/example.json").read_text(encoding="utf-8"))
    with ThreadingHTTPServer(("127.0.0.1", args.port), PreviewHandler) as server:
        server.job_ids = set()
        server.profile = {
            "template_id": profile["template_id"],
            "revision": profile["revision"],
            "workbook_filename": "synthetic_template.xlsx",
        }
        print(f"Block 1 preview at http://127.0.0.1:{server.server_port}/", flush=True)
        print("Demo jobs stay queued. Press Ctrl+C to stop.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
