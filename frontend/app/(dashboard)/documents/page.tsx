"use client";

import { DocumentTable } from "@/components/features/document-upload/document-table";
import { DocumentUploader } from "@/components/features/document-upload/DocumentUploader";
import { useDashboardResource } from "@/hooks/useDashboardResource";
import type { DocumentPage } from "@/types/audit";

export default function DocumentsPage() {
  const { data, error, reload } = useDashboardResource<DocumentPage>("/documents");

  return (
    <section>
      <div className="flex flex-col justify-between gap-4 border-b border-line pb-6 sm:flex-row sm:items-end">
        <div>
          <p className="text-xs uppercase tracking-[0.24em] text-accent">Evidence vault</p>
          <h2 className="mt-2 font-display text-5xl font-bold">Documents</h2>
        </div>
      </div>
      <div className="mt-6">
        <DocumentUploader onUploaded={reload} />
      </div>
      <div className="mt-6">
        {error && <p role="alert" className="text-sm text-red-400">{error}</p>}
        {!error && !data && <p role="status" className="text-sm text-zinc-400">Loading documents…</p>}
        {data && <DocumentTable documents={data.documents} />}
      </div>
    </section>
  );
}
