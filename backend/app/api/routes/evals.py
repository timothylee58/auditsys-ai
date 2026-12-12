import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from loguru import logger

from app.core.auth import CurrentUser, get_current_user, require_admin
from app.core.database import get_async_supabase
from app.evals.ragas_runner import DEFAULT_DATASET_PATH, run_eval_suite

router = APIRouter(prefix="/evals", tags=["evals"])

SUMMARY_FIELDS = (
    "id,run_id,dataset_name,faithfulness,answer_relevancy,context_recall,context_precision,"
    "status,created_at,mode,pipeline,scoring_method,scores,baselines,passed"
)


async def _run_job(job_id: str, user_id: str) -> None:
    client = await get_async_supabase()
    try:
        await (
            client.table("eval_results")
            .update({"status": "running"})
            .eq("id", job_id)
            .eq("user_id", user_id)
            .execute()
        )
        await run_eval_suite(run_id=job_id, user_id=user_id, use_live_agent=True)
    except Exception as exc:  # noqa: BLE001 - record failures without exposing provider data
        # Provider errors may include private evidence or connection details.
        logger.error("eval_job_failed job_id={} error_type={}", job_id, type(exc).__name__)
        await (
            client.table("eval_results")
            .update({"status": "failed"})
            .eq("id", job_id)
            .eq("user_id", user_id)
            .in_("status", ["queued", "running"])
            .execute()
        )


@router.post("/run", status_code=202)
async def trigger_eval_run(
    tasks: BackgroundTasks, user: CurrentUser = Depends(require_admin)
) -> dict:
    """Evaluate the current RAG pipeline against the authenticated admin's evidence."""
    job_id = str(uuid.uuid4())
    client = await get_async_supabase()
    await (
        client.table("eval_results")
        .insert(
            {
                "id": job_id,
                "run_id": job_id,
                "user_id": user.user_id,
                "dataset_name": DEFAULT_DATASET_PATH.stem,
                "mode": "live",
                "status": "queued",
            }
        )
        .execute()
    )
    tasks.add_task(_run_job, job_id, user.user_id)
    return {"job_id": job_id, "status": "queued"}


@router.get("/run/{job_id}")
async def get_job_status(job_id: str, user: CurrentUser = Depends(get_current_user)) -> dict:
    client = await get_async_supabase()
    result = await (
        client.table("eval_results")
        .select(
            "run_id,dataset_name,mode,pipeline,scoring_method,status,scores,baselines,passed,per_question"
        )
        .eq("run_id", job_id)
        .eq("user_id", user.user_id)
        .limit(1)
        .execute()
    )
    if not result.data:
        raise HTTPException(status_code=404, detail="Eval job not found")
    run = result.data[0]
    job = {"job_id": job_id, "status": run["status"]}
    if run["status"] == "completed":
        job["result"] = run
    elif run["status"] == "failed":
        job["error"] = "The live evaluation failed."
    return job


@router.get("/results")
async def list_eval_results(
    limit: int = Query(default=20, ge=1, le=100),
    user: CurrentUser = Depends(get_current_user),
) -> dict:
    """Summarize the caller's runs and historical runs without a recorded owner."""
    client = await get_async_supabase()
    result = await (
        client.table("eval_results")
        .select(SUMMARY_FIELDS)
        .or_(f"user_id.eq.{uuid.UUID(user.user_id)},user_id.is.null")
        .order("created_at", desc=True)
        .limit(limit)
        .execute()
    )
    return {"runs": result.data or []}


@router.get("/results/{run_id}")
async def get_eval_result(run_id: str, user: CurrentUser = Depends(get_current_user)) -> dict:
    client = await get_async_supabase()
    result = await (
        client.table("eval_results")
        .select("*")
        .eq("run_id", run_id)
        .eq("user_id", user.user_id)
        .limit(1)
        .execute()
    )
    if result.data:
        return result.data[0]

    # Historical rows have no trustworthy owner. Only their aggregate metrics
    # can be shared; per-question data can contain tenant-specific information.
    historical = await (
        client.table("eval_results")
        .select(SUMMARY_FIELDS)
        .eq("run_id", run_id)
        .is_("user_id", "null")
        .limit(1)
        .execute()
    )
    if not historical.data:
        raise HTTPException(status_code=404, detail="Eval run not found")
    return historical.data[0]
