FROM python:3.12-slim

WORKDIR /app

# Install system deps for Presidio, PDF parsing, and container healthchecks.
RUN apt-get update && apt-get install -y \
    build-essential \
    curl \
    libpoppler-cpp-dev \
    && rm -rf /var/lib/apt/lists/*

COPY backend/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install the configured Presidio model so the API can validate its first request offline.
ARG PRESIDIO_SPACY_MODEL=en_core_web_lg
ENV PRESIDIO_SPACY_MODEL=${PRESIDIO_SPACY_MODEL}
RUN PIP_NO_CACHE_DIR=1 python -m spacy download "${PRESIDIO_SPACY_MODEL}"

COPY backend/app ./app
COPY backend/scripts ./scripts
COPY backend/pyproject.toml .
ENV AUDITSYS_ML_DIR=/opt/auditsys/ml
COPY ml/golden_datasets/financial_qa_v1.json /opt/auditsys/ml/golden_datasets/
COPY ml/golden_datasets/amber-finch-financial-qa-v1.pdf /opt/auditsys/ml/golden_datasets/
COPY ml/evals/ragas_config.yaml /opt/auditsys/ml/evals/

# Run as an unprivileged user — the app only needs to bind 8000.
RUN useradd --create-home --uid 1000 appuser \
    && install -d -o appuser -g appuser /opt/auditsys/ml/evals/results
USER appuser

EXPOSE 8000

# Healthcheck for Azure Container Apps.
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
  CMD curl -f http://localhost:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
