"use client";

import { useEffect, useState } from "react";
import { apiGet } from "@/lib/api";

export function useDashboardResource<T>(path: string) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [revision, setRevision] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    apiGet<T>(path, controller.signal).then(
      (response) => {
        if (!controller.signal.aborted) setData(response);
      },
      (cause: unknown) => {
        if (!controller.signal.aborted) {
          setError(cause instanceof Error ? cause.message : "Unable to load data.");
        }
      }
    );
    return () => controller.abort();
  }, [path, revision]);

  function reload() {
    setData(null);
    setError(null);
    setRevision((current) => current + 1);
  }

  return { data, error, reload };
}
