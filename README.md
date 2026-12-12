# AuditSys AI

AuditSys AI is a starter full-stack audit assistant for document ingestion, evidence-grounded querying, reviewer queues, immutable audit logs, and evaluation dashboards.

## Stack

- Frontend: Next.js 15, React, TypeScript, Tailwind CSS
- Backend: FastAPI, Pydantic, Python 3.12
- Local services: PostgreSQL, Redis
- Deployment target: Azure Container Apps with Azure Container Registry

## Local Development

```powershell
Copy-Item .env.example .env
npm install
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .\backend[dev]
npm run dev
```

In another terminal:

```powershell
.\.venv\Scripts\Activate.ps1
npm run api
```

Frontend runs at `http://localhost:3000`; API runs at `http://localhost:8000`.

## Docker

```powershell
docker compose -f infra/docker/docker-compose.yml up --build
```

Build the staging API image from the repository root with `docker build -f backend/Dockerfile .`. The image includes the evaluation dataset and scorer configuration.

## Live evaluation

Index documents under the Supabase user whose retrieval you want to evaluate. To start a run through the API, sign in as that user and include their UUID in the API's `ADMIN_USER_IDS` setting. Send their bearer token with `POST /evals/run`, poll `GET /evals/run/{job_id}`, and read the completed record at `GET /evals/results/{job_id}`.

With the backend environment configured, an operator can also set `SUPABASE_USER_ID` to the evidence owner's UUID and run the suite from the repository root.

```sh
python backend/scripts/run_evals.py --live --user-id "$SUPABASE_USER_ID"
```

Each live run generates fresh answers with the configured RAG pipeline and grades them against retrieved evidence and the dataset references. Results include the pipeline, scorer, per-question evidence counts, and aggregate scores. The default live scorer, `azure-rubric-v1`, uses Azure OpenAI. Its `passed` field is null until thresholds are calibrated in `live_baselines`. To score stored fixtures with RAGAS, install the backend's `evals` extra and run the CLI without arguments.

## Azure Deployment

The Bicep template in `infra/azure/main.bicep` provisions an Azure Container Apps environment, ACR, Log Analytics, and frontend/backend container apps. Build and push images to ACR, then deploy the template with the image tags.

## Netlify Deployment

The frontend is configured for Netlify through `netlify.toml`.

Recommended Netlify flow:

```powershell
npm install
npm run build --workspace frontend
netlify deploy --build
```

Set `NEXT_PUBLIC_API_BASE_URL` in Netlify environment variables to your deployed Azure Container Apps API URL.
