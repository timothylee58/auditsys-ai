"use client";

import { useCallback, useEffect, useState } from "react";
import { Button } from "@/components/ui/button";
import { apiGet, apiPost } from "@/lib/api";

interface EvalRun {
  id: string;
  run_id: string;
  dataset_name: string;
  faithfulness: number | null;
  answer_relevancy: number | null;
  context_recall: number | null;
  context_precision: number | null;
  status: string;
  created_at: string;
  mode: "live" | "precomputed" | null;
  pipeline: string | null;
  scoring_method: string | null;
  scores: Record<string, number> | null;
  baselines: Record<string, number> | null;
  passed: boolean | null;
}

const METRIC_LABELS: Record<string, string> = {
  faithfulness: "Faithfulness",
  answer_relevancy: "Answer relevancy",
  context_recall: "Context recall",
  context_precision: "Context precision",
  expected_page_coverage: "Expected-page citation coverage",
};

const percent = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 2 });

export default function EvalsPage() {
  const [runs, setRuns] = useState<EvalRun[]>([]);
  const [isRunning, setIsRunning] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadRuns = useCallback(() => apiGet<{ runs: EvalRun[] }>("/evals/results"), []);

  const refresh = useCallback(async () => {
    try {
      setRuns((await loadRuns()).runs);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load eval results");
    }
  }, [loadRuns]);

  useEffect(() => {
    // Initial load: setState only inside promise callbacks (never
    // synchronously in the effect body) per react-hooks/set-state-in-effect.
    let cancelled = false;
    loadRuns().then(
      ({ runs }) => {
        if (!cancelled) setRuns(runs);
      },
      (err) => {
        if (!cancelled)
          setError(err instanceof Error ? err.message : "Failed to load eval results");
      }
    );
    return () => {
      cancelled = true;
    };
  }, [loadRuns]);

  async function runEvals() {
    setIsRunning(true);
    setError(null);
    try {
      const { job_id } = await apiPost<{ job_id: string }>("/evals/run");
      await pollJob(job_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Eval run failed");
    } finally {
      await refresh();
      setIsRunning(false);
    }
  }

  async function pollJob(jobId: string, attempt = 0): Promise<void> {
    if (attempt > 120) throw new Error("The evaluation is still running. Check its status in the run history.");
    const job = await apiGet<{ status: string; error?: string }>(`/evals/run/${jobId}`);
    if (job.status === "failed") throw new Error(job.error || "The evaluation failed.");
    if (job.status === "completed") return;
    await new Promise((resolve) => setTimeout(resolve, 5000));
    return pollJob(jobId, attempt + 1);
  }

  const completed = runs.filter((run) => run.status === "completed");
  const latest = completed[0];
  const metricKeys = latest?.scores
    ? Object.keys(latest.scores)
    : Object.keys(METRIC_LABELS).filter((key) => latest && key in latest);
  const previous = completed.slice(1).find((run) =>
    run.scoring_method === latest.scoring_method && run.mode === latest.mode &&
    run.pipeline === latest.pipeline && run.dataset_name === latest.dataset_name
  );

  return (
    <section>
      <div className="flex flex-col justify-between gap-4 border-b border-line pb-6 sm:flex-row sm:items-end">
        <div>
          <p className="text-xs uppercase tracking-[0.24em] text-accent">Quality gates</p>
          <h2 className="mt-2 font-display text-5xl font-bold">Evaluation Dashboard</h2>
        </div>
        <Button type="button" disabled={isRunning} onClick={runEvals}>
          {isRunning ? "Running…" : "Run Evals"}
        </Button>
      </div>

      {error && <p className="mt-4 text-sm text-red-400">{error}</p>}

      {latest ? (
        <div className="mt-8 grid gap-4 md:grid-cols-4">
          {metricKeys.map((key) => {
            const label = METRIC_LABELS[key] ?? key.replaceAll("_", " ");
            const score = latest.scores?.[key] ?? latest[key as keyof EvalRun] as number | null;
            const prevScore = previous?.scores?.[key] ?? previous?.[key as keyof EvalRun] as number | null | undefined;
            const trend = score != null && prevScore != null ? score - prevScore : null;
            const floor = latest.baselines?.[key];
            return (
              <article key={key} className="rounded-md border border-line bg-panel p-6">
                <p className="text-sm text-zinc-400">{label}</p>
                <p className="mt-3 font-display text-5xl font-bold text-accent">
                  {score != null ? percent.format(score) : "—"}
                </p>
                {floor != null && score != null && (
                  <p className="mt-2 text-xs text-zinc-400">
                    {score >= floor ? "Met" : "Below"} {percent.format(floor)} minimum
                  </p>
                )}
                {trend != null && (
                  <p className={trend >= 0 ? "mt-2 text-xs text-accent" : "mt-2 text-xs text-red-400"}>
                    {trend >= 0 ? "▲" : "▼"} {Math.abs(Math.round(trend * 100))}pt vs last run
                  </p>
                )}
              </article>
            );
          })}
        </div>
      ) : (
        <p className="mt-8 rounded-md border border-line bg-panel/50 p-6 text-sm text-zinc-400">
          No completed evaluations yet.
        </p>
      )}

      {runs.length > 0 && (
        <div className="mt-8">
          <p className="mb-2 text-xs uppercase tracking-[0.18em] text-zinc-500">History</p>
          <ul className="space-y-2">
            {runs.map((run) => (
              <li key={run.id} className="rounded-md border border-line bg-panel/60 p-3 text-sm text-zinc-300">
                {new Date(run.created_at).toLocaleString()} · {run.dataset_name} · {run.status}
                {run.pipeline && ` · ${run.pipeline}`}
                {run.scoring_method && ` · ${run.scoring_method}`}
                {run.passed != null && (run.passed ? " · Passed baseline" : " · Below baseline")}
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}
