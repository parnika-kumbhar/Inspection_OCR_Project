# Inspection OCR

Starter folder structure for the proposed 13-block Python implementation. The Python files contain module descriptions and the frontend files are placeholders. The template profile is an illustrative JSON example.

## Production scaffold status

This folder contains all 100 repository paths from the production file map. It keeps the original application and WorkflowContext starter code and adds the remaining implementation slots. Some slots have configuration examples or synthetic fixtures. The OCR pipeline, deployment, and publishing jobs require implementation.

Start with the existing WorkflowContext tests below. Keep shared job fields in `backend/inspection_ocr/schemas.py`. Config files, scripts, and fixtures under `tests/`, `evaluation/`, `deploy/`, and `docs/` provide the starting points for the rest of the work.

## Block-to-file map

Short backend paths below are relative to `backend/inspection_ocr/`. Frontend paths and `template_profiles/` are relative to the project root.

| Block | Responsibility | Files | Purpose |
|---|---|---|---|
| 1 | Document upload | `frontend/index.html`, `frontend/static/upload.js` | Upload report and select a template. |
| 2 | FastAPI backend | `backend/inspection_ocr/main.py`, `api/jobs.py`, `worker.py` | Receive files and coordinate processing and job status. |
| 3 | Document type detection | `pipeline/classify.py` | Route pages or regions to native extraction or OCR. |
| 4 | Direct text extraction | `pipeline/extract_text.py` | Extract text and positions from selectable PDFs. |
| 5 | Image preprocessing and alignment | `pipeline/preprocess.py` | Render, align, and crop scan evidence. |
| 6 | OCR engine | `pipeline/ocr.py`, `providers/azure.py` | Run Azure OCR and preserve raw and normalized results. |
| 7 | Field and table mapping | `pipeline/map_fields.py`, `template_profiles/` | Match readings to item, sample, and output cell. |
| 8 | Vision LLM validation | `pipeline/verify_vision.py`, `providers/groq.py` | Get an independent transcription from the crop. |
| 9 | Readings verified? | `pipeline/decide.py` | Decide which fields pass verification or need review. |
| 10 | Vision LLM fallback | `pipeline/fallback.py`, `providers/qwen.py` | Save a second reading as a review proposal. |
| 11 | Human review queue | `frontend/review.html`, `frontend/static/review.js`, `api/reviews.py` | Review source evidence and confirm or correct the value. |
| 12 | Business rule validation | `pipeline/validate_rules.py` | Check confirmed readings against engineering tolerances. |
| 13 | Excel or Google Sheets export | `pipeline/export.py`, `providers/google.py`, `api/reports.py` | Write results and make the report and audit available. |

## Shared files

- `config.py` holds backend settings. Provider credentials come from the runtime environment.
- `schemas.py` holds shared data contracts for the API, worker, and pipeline.
- `storage.py` handles files and evidence. `db.py` handles durable job and review state.
- `backend/migrations/` holds planned database schema migrations.
- `tests/` holds planned test cases and fixtures.

The worker calls the processing stages. Cloud requests live in the provider adapters, and acceptance decisions live in the pipeline. Template revisions belong in `template_profiles/`, with destination cells and limits defined per field.

## Shared workflow context

Import `WorkflowContext` from `inspection_ocr.schemas` and pass it as `ctx`.
Each job has its own instance. Use the team guide for field ownership and updates.
`tests/fixtures/workflow_context.json` shows the state of a sample waiting for review.

Run the schema tests from the project root in PowerShell:

```powershell
py -3 -m venv .venv
$python = ".\.venv\Scripts\python.exe"
& $python -m pip install -r requirements.txt
$env:PYTHONPATH = "backend"
& $python -m unittest discover -s tests -v
```
