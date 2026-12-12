"""Evaluate a caller-scoped graph run, or score stored dataset fixtures with RAGAS."""

from __future__ import annotations

import asyncio
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from loguru import logger

from app.core.database import get_supabase
from app.core.settings import settings
from app.evals import azure_rubric
from app.services.query_service import run_rag_pipeline

REPO_ROOT = Path(__file__).resolve().parents[3]
ML_DIR = Path(os.environ.get("AUDITSYS_ML_DIR", REPO_ROOT / "ml"))
DEFAULT_CONFIG_PATH = ML_DIR / "evals" / "ragas_config.yaml"
DEFAULT_DATASET_PATH = ML_DIR / "golden_datasets" / "financial_qa_v1.json"
TABLE = "eval_results"
EXPECTED_PAGE_COVERAGE = "expected_page_coverage"


@dataclass
class EvalResult:
    run_id: str
    dataset_path: Path
    scores: dict[str, float]
    baselines: dict[str, float]
    per_question: list[dict[str, Any]] = field(default_factory=list)
    passed: bool | None = None
    mode: str = "precomputed"
    scoring_method: str = "ragas"
    pipeline: str | None = None

    def summary(self) -> str:
        lines = [f"Run ID: {self.run_id}", f"Dataset: {self.dataset_path}", ""]
        lines.append(f"{'metric':<20}{'score':<10}{'baseline':<10}{'status'}")
        for name, score in self.scores.items():
            threshold = self.baselines.get(name)
            ok = threshold is None or score >= threshold
            status = "—" if threshold is None else ("PASS" if ok else "FAIL")
            baseline_str = f"{threshold:.2f}" if threshold is not None else "-"
            lines.append(f"{name:<20}{score:<10.3f}{baseline_str:<10}{status}")
        lines.append("")
        if self.passed is None:
            lines.append("No baselines configured for this scoring method.")
        else:
            lines.append("All baselines met" if self.passed else "Eval regression detected")
        return "\n".join(lines)


def _load_config(config_path: Path) -> dict[str, Any]:
    with open(config_path) as f:
        return yaml.safe_load(f)


def _load_dataset(dataset_path: Path) -> dict[str, Any]:
    with open(dataset_path) as f:
        return json.load(f)


def _validate_page_expectations(dataset: dict[str, Any]) -> None:
    digest = dataset.get("expected_document_sha256")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("Expected-page scoring requires a lowercase expected_document_sha256")
    for item in dataset["items"]:
        page = item.get("expected_page")
        if type(page) is not int or page < 1:
            raise ValueError(f"Expected a positive integer expected_page for {item['id']}")


def _resolve_expected_document(user_id: str, digest: str) -> str | None:
    result = (
        get_supabase().table("documents")
        .select("id")
        .eq("uploaded_by", user_id)
        .eq("content_hash", digest)
        .eq("status", "indexed")
        .limit(1)
        .execute()
    )
    return result.data[0]["id"] if result.data else None


async def _collect_rows(
    items: list[dict[str, Any]], *, user_id: str | None, audit_grade: bool
) -> list[dict[str, Any]]:
    rows = []
    for item in items:
        row = {key: item[key] for key in ("id", "question", "ground_truth")}
        if user_id is None:
            row.update(answer=item.get("answer", ""), contexts=item.get("contexts") or [""])
        else:
            result = await run_rag_pipeline(
                item["question"], user_id=user_id, audit_grade=audit_grade
            )
            if audit_grade:
                # The audit graph's context.chunks contains only the final citations;
                # its spans contain the authorized retrievals, including on refusal.
                contexts = [span.text for span in result.get("spans", [])]
            else:
                chunks = result.get("context", {}).get("chunks", [])
                contexts = [chunk["content"] for chunk in chunks if chunk.get("content")]
            # Save only the source coordinates needed to check attribution.
            # Citation objects from the audit graph also contain private excerpts.
            row.update(
                answer=result["answer"],
                contexts=contexts,
                refused=result.get("status") == "refused",
                cited_sources=[
                    {"document_id": citation["document_id"], "page_number": citation.get("page_number")}
                    for citation in result.get("citations", [])
                ],
                context_count=len(contexts),
            )
        rows.append(row)
    return rows


def _score_with_ragas(rows: list[dict[str, Any]], metric_names: list[str]) -> dict[str, Any]:
    # ragas is an optional eval-only dependency ([project.optional-dependencies]
    # evals) — it is not installed with the runtime service. Fail with an
    # actionable message instead of a bare ImportError.
    try:
        from datasets import Dataset
        from ragas import evaluate
        from ragas.metrics import answer_relevancy, context_precision, context_recall, faithfulness
    except ImportError as exc:  # pragma: no cover - depends on optional extra
        raise RuntimeError(
            "ragas is not installed; install the eval extra with "
            "'pip install -e \".[evals]\"' from backend/"
        ) from exc

    metric_map = {
        "faithfulness": faithfulness,
        "answer_relevancy": answer_relevancy,
        "context_recall": context_recall,
        "context_precision": context_precision,
    }
    metrics = [metric_map[name] for name in metric_names if name in metric_map]

    dataset = Dataset.from_list(
        [
            {
                "question": row["question"],
                "answer": row["answer"],
                "contexts": row["contexts"],
                "ground_truth": row["ground_truth"],
            }
            for row in rows
        ]
    )
    result = evaluate(dataset, metrics=metrics)
    df = result.to_pandas()

    per_question = []
    for row, (_, scored) in zip(rows, df.iterrows()):
        per_question.append(
            {
                "id": row["id"],
                "question": row["question"],
                **{name: float(scored[name]) for name in metric_names if name in scored},
            }
        )

    summary = {name: float(df[name].mean()) for name in metric_names if name in df.columns}
    return {"summary": summary, "per_question": per_question}


def _persist_to_supabase(record: dict[str, Any]) -> None:
    get_supabase().table(TABLE).upsert(record, on_conflict="id").execute()


def _save_results_file(result: EvalResult, results_dir: Path) -> None:
    results_dir.mkdir(parents=True, exist_ok=True)
    out_path = results_dir / f"{result.run_id}.json"
    payload = {
        "run_id": result.run_id,
        "dataset_path": str(result.dataset_path),
        "mode": result.mode,
        "pipeline": result.pipeline,
        "scoring_method": result.scoring_method,
        "scores": result.scores,
        "baselines": result.baselines,
        "passed": result.passed,
        "per_question": result.per_question,
        "created_at": datetime.now(UTC).isoformat(),
    }
    out_path.write_text(json.dumps(payload, indent=2))
    logger.info("eval_results_saved path={}", out_path)


def _write_github_step_summary(result: EvalResult) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = ["## Evaluation below baseline", "", f"Run `{result.run_id}` fell below baseline.", ""]
    lines.append("| metric | score | baseline | status |")
    lines.append("|---|---|---|---|")
    for name, score in result.scores.items():
        threshold = result.baselines.get(name)
        ok = threshold is None or score >= threshold
        status = "✅" if ok else "❌"
        baseline_str = f"{threshold:.2f}" if threshold is not None else "-"
        lines.append(f"| {name} | {score:.3f} | {baseline_str} | {status} |")
    with open(summary_path, "a") as f:
        f.write("\n".join(lines) + "\n")


async def run_eval_suite(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    config_path: Path = DEFAULT_CONFIG_PATH,
    use_live_agent: bool = False,
    user_id: str | None = None,
    run_id: str | None = None,
) -> EvalResult:
    """Evaluate all rows. Live evaluations require an explicit evidence owner."""
    if use_live_agent and (not user_id or not user_id.strip()):
        raise ValueError("A user ID is required for live evaluation")
    if user_id is not None and not use_live_agent:
        raise ValueError("A user ID can only be used for live evaluation")
    scoring_method = azure_rubric.METHOD if use_live_agent else "ragas"

    config = _load_config(config_path)
    baseline_key = "baselines" if scoring_method == "ragas" else "live_baselines"
    baselines: dict[str, float] = config.get(baseline_key, {})
    dataset = _load_dataset(dataset_path)
    items = dataset["items"]
    min_samples = config.get("dataset", {}).get("min_samples") or 1
    if not items or len(items) < min_samples:
        raise ValueError(
            f"Dataset {dataset_path} has {len(items)} samples, below min_samples={min_samples}"
        )

    score_pages = use_live_agent and (
        EXPECTED_PAGE_COVERAGE in baselines or "expected_document_sha256" in dataset
    )
    expected_document_id = None
    if score_pages:
        _validate_page_expectations(dataset)
        expected_document_id = await asyncio.to_thread(
            _resolve_expected_document, user_id, dataset["expected_document_sha256"]
        )

    run_id = run_id or str(uuid.uuid4())
    mode = "live" if use_live_agent else "precomputed"
    audit_grade = settings.audit_grade_pipeline
    pipeline = ("audit-grade" if audit_grade else "legacy-rag") if use_live_agent else None
    logger.info(
        "eval_run_start run_id={} items={} mode={} scorer={}",
        run_id,
        len(items),
        mode,
        scoring_method,
    )

    rows = await _collect_rows(items, user_id=user_id, audit_grade=audit_grade)
    if use_live_agent:
        scored = await azure_rubric.score_rows(rows)
        for scores, row, item in zip(scored["per_question"], rows, items, strict=True):
            scores.update(
                context_count=row["context_count"],
                citation_count=len(row["cited_sources"]),
                cited_sources=row["cited_sources"],
            )
            if score_pages:
                expected_page = item["expected_page"]
                hit = expected_document_id is not None and not row["refused"] and any(
                    source["document_id"] == expected_document_id
                    and type(source["page_number"]) is int
                    and source["page_number"] == expected_page
                    for source in row["cited_sources"]
                )
                scores.update(
                    expected_document_id=expected_document_id,
                    expected_page=expected_page,
                    expected_page_hit=hit,
                )
        if score_pages:
            hits = sum(scores["expected_page_hit"] for scores in scored["per_question"])
            scored["summary"][EXPECTED_PAGE_COVERAGE] = hits / len(items)
    else:
        scored = await asyncio.to_thread(_score_with_ragas, rows, list(baselines))
    summary = scored["summary"]
    passed = (
        all(summary[name] >= threshold for name, threshold in baselines.items())
        if baselines
        else None
    )
    result = EvalResult(
        run_id=run_id,
        dataset_path=dataset_path,
        scores=summary,
        baselines=baselines,
        per_question=scored["per_question"],
        passed=passed,
        mode=mode,
        scoring_method=scoring_method,
        pipeline=pipeline,
    )

    record = {
        "id": run_id,
        "run_id": run_id,
        "dataset_name": dataset_path.stem,
        "mode": mode,
        "pipeline": pipeline,
        "user_id": user_id,
        "scoring_method": scoring_method,
        "scores": summary,
        "baselines": baselines,
        "passed": passed,
        "per_question": result.per_question,
        "status": "completed",
    }
    # The historic numeric columns are RAGAS measurements. Rubric scores live
    # only in the versioned run's scores field so old charts cannot mix them.
    if scoring_method == "ragas":
        for name in ("faithfulness", "answer_relevancy", "context_recall", "context_precision"):
            record[name] = summary.get(name)

    reporting = config.get("reporting", {})
    if reporting.get("save_results"):
        path = Path(reporting.get("results_path", "ml/evals/results/"))
        results_dir = (
            ML_DIR.joinpath(*path.parts[1:]) if path.parts[:1] == ("ml",) else REPO_ROOT / path
        )
        _save_results_file(result, results_dir)
    if reporting.get("notify_on_failure") and passed is False:
        _write_github_step_summary(result)

    try:
        await asyncio.to_thread(_persist_to_supabase, record)
    except Exception:
        if use_live_agent:
            raise
        logger.warning("Offline run {} could not be saved to Supabase", run_id)

    logger.info("eval_run_complete run_id={} passed={} summary={}", run_id, passed, summary)
    return result
