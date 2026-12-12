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

Upload [the benchmark financial report](ml/golden_datasets/amber-finch-financial-qa-v1.pdf) through Documents under the Supabase user whose retrieval you want to evaluate. Wait for indexing to finish. To start a run through the API, sign in as that user and include their UUID in the API's `ADMIN_USER_IDS` setting. Send their bearer token with `POST /evals/run`, poll `GET /evals/run/{job_id}`, and read the completed record at `GET /evals/results/{job_id}`.

With the backend environment configured, an operator can also set `SUPABASE_USER_ID` to the evidence owner's UUID and run the suite from the repository root.

```sh
python backend/scripts/run_evals.py --live --user-id "$SUPABASE_USER_ID"
```

Each live run generates fresh answers with the configured RAG pipeline. Its saved `passed` value is true only when every score meets its floor. A score below its floor produces a completed result with `passed=false`. The CLI also exits unsuccessfully for that result. To score stored fixtures with RAGAS, install the backend's `evals` extra and run the CLI without arguments.

| Live metric | Initial floor | Calibration evidence |
| --- | ---: | --- |
| Faithfulness | 0.95 | 1.00 in both staging runs |
| Answer relevancy | 0.95 | 1.00 in both staging runs |
| Context recall | 0.90 | 0.9375 and 0.95 |
| Expected-page citation coverage | 1.00 | All 20 expected pages verified after the citation fix |

The initial Azure rubric floors use the next lower five-percentage-point increment below the lower observed mean. The two calibration runs were `256799c5-c062-4c6d-b807-5b8b00c089ff` and `dfdd63e2-cb36-494b-a180-aa4a0e14ee75`, both using `azure-rubric-v1`, the legacy RAG pipeline, and the same 20 synthetic evidence passages. These are regression thresholds for this benchmark.

Expected-page coverage is computed directly from the returned citations. Each question earns one hit when any citation names its annotated page in the indexed benchmark PDF owned by the caller. The runner identifies the PDF by its SHA-256. A missing benchmark, an abstention, or a citation to the same page in another document earns zero credit for the affected questions. All 20 questions count in the denominator. The result stores the per-question matches and the floors used for that run.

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
