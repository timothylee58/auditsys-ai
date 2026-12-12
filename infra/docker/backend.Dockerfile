FROM python:3.12-slim AS runner
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# Copy the full backend source BEFORE the editable install: `pip install -e .`
# performs package discovery and fails (or installs a stub) when app/ is
# missing at build time.
COPY backend/pyproject.toml ./pyproject.toml
COPY backend/app ./app
RUN pip install --no-cache-dir -e .

ENV AUDITSYS_ML_DIR=/opt/auditsys/ml
COPY ml/golden_datasets/financial_qa_v1.json /opt/auditsys/ml/golden_datasets/
COPY ml/golden_datasets/amber-finch-financial-qa-v1.pdf /opt/auditsys/ml/golden_datasets/
COPY ml/evals/ragas_config.yaml /opt/auditsys/ml/evals/
RUN useradd -m appuser && chown -R appuser:appuser /app \
    && install -d -o appuser -g appuser /opt/auditsys/ml/evals/results
USER appuser

EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
