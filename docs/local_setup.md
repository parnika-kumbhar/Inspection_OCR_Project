# Local backend setup

Run the commands in the project README to start the development stack. The API serves the portal at `/` and interactive API documentation at `/docs` on the same loopback address. Docker Compose runs the Alembic migration before starting the API and worker. Its PostgreSQL credentials are for local development. The database, Redis and artifact storage are internal to the Compose project.

## Submit and inspect a job

The sample registered layout pairs `template_profiles/example.json` with `tests/fixtures/synthetic_template.xlsx`. You can also choose **Upload a workbook and mapping profile** and upload those two files along with the sample PDF. The API checks the report format, workbook and worksheet, profile schema, and any supplied part number and revision. Reports and workbooks have a 25 MiB limit each. Mapping profiles have a 1 MiB limit.

The server stores the report, workbook and profile under a new UUID in the private artifact volume. Each job keeps its own immutable input copies. PostgreSQL stores the workflow snapshot, next stage, dispatch deadline and transition history. A successful submission returns HTTP 202 and a status URL. To check or retry a job in PowerShell, copy the reference from the receipt:

```powershell
$api = "http://$(docker compose port api 8000)"
$job = Read-Host "Job reference"
Invoke-RestMethod "$api/jobs/$job"
Invoke-RestMethod -Method Post "$api/jobs/$job/retry"
docker compose logs --tail 30 worker
```

Retry accepts a failed job, preserves its ID, and resumes its saved stage. Block 3 verifies the stored file signature and saves a per-page routing plan. Open **View page routing** on the refreshed receipt or request `GET /jobs/{job_id}/pages`. PDF dimensions are in points and image dimensions in pixels. Region boxes use displayed-page coordinates normalized to 0?1 from the top left. Hidden or visibly undecodable text and possible vector lettering go to OCR. A page with no usable evidence gets a full-page OCR fallback. The heuristics cannot identify every plausible-looking text encoding error. Block 4 processes the visible native regions. **View extracted text** or `GET /jobs/{job_id}/native-text` shows original word and value text, page and normalized bounds, label and token references, and proposed table cells with zero-based row and column indices. It uses PyMuPDF grid detection for ruled tables and positional heuristics for aligned rows. Empty native regions, unresolved explicit labels, and empty ruled cells for required item and sample pairs are recorded in `ocr_fallbacks` with page coordinates. Fully native reports continue to `map_fields`. Reports needing OCR run Block 5 and then reach the implemented `ocr` stage. The Block 1 preview script is still available for a standalone demonstration with simulated receipts.

## Inspect a preprocessed page

Upload a PNG, JPEG, or PDF with a scanned region, select the registered example template, and refresh the receipt. **View preprocessed pages** opens `GET /jobs/{job_id}/preprocessing`. Each page links to its original and processed PNGs, a JSON transform, and both versions of available crops. PDF rendering respects the crop box and page rotation, targeting 200 dpi with a 3,200-pixel longest side. For image uploads the original PNG preserves the displayed resolution and EXIF orientation. The uploaded source file remains in private job storage.

The worker deskews a page when multiple lines agree on its tilt. It uses grayscale and applies local contrast enhancement to low-contrast or unevenly lit pages. Transform matrices map **displayed original pixel edges** to processed pixel edges and back. Sizes are `[width, height]`. To map a normalized point from Block 3 or 4, multiply its coordinates by the original size before applying the forward matrix and dividing by the homogeneous coordinate.

## Specify a known scan layout

The bundled example profile contains workbook mappings only. For a calibrated physical form, add `alignment_pages` to the uploaded JSON profile. Each anchor is the normalized center of a printed grid intersection on the reference page. Choose at least four distinct, widely spaced intersections. The width and height specify the desired aligned image size in pixels. For example, a 600 by 600 reference grid might use:

```json
"alignment_pages": [{
  "page_number": 1, "width": 600, "height": 600,
  "anchors": [[0.15,0.15], [0.50,0.15], [0.85,0.15],
              [0.15,0.50], [0.50,0.50], [0.85,0.50],
              [0.15,0.85], [0.50,0.85], [0.85,0.85]]
}]
```

An individual entry in `fields` can then specify its cell on the reference page:

```json
"source_roi": {
  "page_number": 1,
  "box": {"x0": 0.52, "y0": 0.56, "x1": 0.82, "y1": 0.68}
}
```

Use coordinates measured from your own form. Matching assumes the form approximately fills the scan and looks near each expected anchor after deskewing. Asymmetric layouts can resolve a sideways scan; symmetric grids depend on the displayed orientation. A reliable perspective fit produces field-linked crops. If matching is weak or ambiguous, `alignment` is `unreliable` and `unresolved_fields` gives the reason for each affected field. Without configured anchors the status is `not_attempted`. In either case, source-region crops remain available for OCR.

## Worker and stage contract

The API dispatch loop scans persisted work and retries delivery after Redis outages. Workers take a PostgreSQL row lock per stage. Each successful stage commits its updated workflow context and advances the stage pointer in the same transaction. Interrupted stages resume from the last committed checkpoint. A lookup of a terminal job is a no-op for the worker.

Pipeline modules implement `run(ctx, directory)`, where `ctx` is the shared `WorkflowContext` and `directory` contains the job's inputs. File references in new jobs are relative to that directory. Handlers update the context and may request human review. Stage side effects must support replay if a process exits before its checkpoint commits. Export handlers should use stable per-job output paths and record a stable external destination before publishing to a remote service.

The status API includes a review URL for jobs awaiting review and report and audit links for each completed export. When a worker finds an already recorded export with the requested artifacts, it reuses it. The worker saves a local export checkpoint before committing the final database transition.

## Run the tests

```powershell
py -3.12 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
& .\.venv\Scripts\python.exe -m pytest -q
```

The regression tests use an isolated SQLite database and private temporary files. The Compose stack exercises the PostgreSQL locks, Redis dispatch and RQ process boundary.

## Integrated output and OCR settings

The Docker worker uses Qwen OCR by default. Copy `.env.example` to `.env`, start local Ollama with a compatible vision model, and set `QWEN_OCR_MODEL`, `QWEN_MODEL`, `GROQ_API_KEY` and `GROQ_MODEL`. The Docker endpoint defaults to `http://host.docker.internal:11434/v1/chat/completions`; for a standalone worker use `http://localhost:11434/v1/chat/completions` and export `OCR_PROVIDER=qwen`. Azure is optional and only used with `OCR_PROVIDER=azure` (standalone legacy default). Local OCR requires adequate memory and may take minutes per page.

The completed job exposes `downloads.xlsx.report` and `downloads.xlsx.audit` from `GET /jobs/{job_id}`. Excel cells hold confirmed or verified values only. Tolerance outcomes—including out-of-tolerance readings—are recorded in the audit, not treated as product approval. Google Sheets is deliberately disabled until its publishing adapter and credentials are configured. The bundled simple PDF is useful for the human-review path; automated table mapping expects Item, B-No, and numbered sample columns as specified in the profile and tested with synthetic ruled tables.

