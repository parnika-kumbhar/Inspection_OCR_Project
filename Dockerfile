FROM python:3.12-slim
WORKDIR /app
ENV PYTHONPATH=/app/backend PYTHONUNBUFFERED=1
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backend backend
COPY frontend frontend
COPY template_profiles template_profiles
COPY tests/fixtures/synthetic_template.xlsx tests/fixtures/synthetic_template.xlsx
CMD ["uvicorn", "inspection_ocr.main:app", "--host", "0.0.0.0", "--port", "8000"]
