-- AuditSys AI — canonical Supabase schema
-- ========================================
-- Single source of truth for the app's tables. This file is mirrored
-- verbatim into supabase/migrations/ so `supabase db push` and a manual
-- psql run produce identical schemas. Do not edit one without the other.
--
-- Requires: pgvector + pgcrypto extensions.
--
-- Reconciliation notes (2026-10):
--   * documents rows are written by app/services/ingestion_service.py and
--     read by match_document_chunks below — column names here are the
--     contract (uploaded_by, status 'processing'|'indexed'|'failed'|'deleted').
--   * documents unique key is (content_hash, uploaded_by): two tenants may
--     hold identical documents without colliding.
--   * audit_log is append-only: RLS allows service_role INSERT/SELECT only,
--     and a BEFORE UPDATE/DELETE trigger additionally blocks the service
--     role, which would otherwise bypass RLS.

create extension if not exists vector;
create extension if not exists pgcrypto;

-- ---------------------------------------------------------------------------
-- documents
-- ---------------------------------------------------------------------------
create table if not exists documents (
    id uuid primary key default gen_random_uuid(),
    filename text not null,
    entity text,
    doc_date date,
    content_hash text not null,
    page_count int not null default 0,
    chunk_count int not null default 0,
    status text not null default 'processing', -- processing | indexed | failed | deleted
    uploaded_by uuid not null,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create index if not exists documents_status_idx on documents (status);
create index if not exists documents_uploaded_by_idx on documents (uploaded_by);
-- Per-tenant uniqueness: the same file may exist once per owner.
create unique index if not exists documents_content_hash_uploaded_by_idx
    on documents (content_hash, uploaded_by);

-- ---------------------------------------------------------------------------
-- document_chunks
-- ---------------------------------------------------------------------------
create table if not exists document_chunks (
    id uuid primary key default gen_random_uuid(),
    document_id uuid not null references documents (id) on delete cascade,
    chunk_index int not null,
    content text not null,
    embedding vector(3072), -- text-embedding-3-large
    page_number int,
    token_count int,
    created_at timestamptz not null default now()
);

create index if not exists document_chunks_document_id_idx on document_chunks (document_id);

-- text-embedding-3-large is 3072-dim, above pgvector's 2000-dim cap for
-- indexing the native `vector` type (ivfflat and hnsw alike). Index a
-- halfvec cast instead (pgvector >=0.7 supports halfvec up to 4000 dims);
-- match_document_chunks casts query_embedding the same way so the planner
-- can use this index.
create index if not exists document_chunks_embedding_idx
    on document_chunks using hnsw ((embedding::halfvec(3072)) halfvec_cosine_ops);

-- ---------------------------------------------------------------------------
-- audit_log (append-only, enforced by trigger + RLS below)
-- ---------------------------------------------------------------------------
create table if not exists audit_log (
    id uuid primary key default gen_random_uuid(),
    session_id text not null,
    user_id text,
    query text not null,
    answer text,
    citations jsonb not null default '[]'::jsonb,
    confidence_score numeric,
    prompt_version text,
    model_name text,
    trace_id text,
    status text not null default 'answered', -- answered | pending_review | rejected
    review_item_id uuid,
    pii_detected boolean not null default false,
    validation_passed boolean not null default true,
    validation_errors jsonb not null default '[]'::jsonb,
    created_at timestamptz not null default now()
);

create index if not exists audit_log_session_id_idx on audit_log (session_id);
create index if not exists audit_log_created_at_idx on audit_log (created_at desc);
create index if not exists audit_log_status_idx on audit_log (status);
create index if not exists audit_log_user_created_idx on audit_log (user_id, created_at desc);

-- ---------------------------------------------------------------------------
-- review_queue (HITL)
-- ---------------------------------------------------------------------------
create table if not exists review_queue (
    id uuid primary key default gen_random_uuid(),
    session_id text not null,
    user_id text,
    query text not null,
    draft_answer text not null,
    citations jsonb not null default '[]'::jsonb,
    confidence_score numeric,
    status text not null default 'pending', -- pending | approved | rejected | overridden
    reviewer_id text,
    reviewed_at timestamptz,
    reviewer_action text, -- approve | reject | override
    override_answer text,
    reviewer_notes text,
    created_at timestamptz not null default now()
);

create index if not exists review_queue_status_idx on review_queue (status);
create index if not exists review_queue_session_id_idx on review_queue (session_id);

-- ---------------------------------------------------------------------------
-- eval_results
-- ---------------------------------------------------------------------------
create table if not exists eval_results (
    id uuid primary key default gen_random_uuid(),
    run_id text not null,
    dataset_name text not null default 'financial_qa_v1',
    faithfulness numeric,
    answer_relevancy numeric,
    context_recall numeric,
    context_precision numeric,
    per_question jsonb not null default '[]'::jsonb,
    status text not null default 'completed', -- running | completed | failed
    created_at timestamptz not null default now()
);

create index if not exists eval_results_run_id_idx on eval_results (run_id);

-- ---------------------------------------------------------------------------
-- document_schema_registry — tracks extracted-field schemas per document type
--
-- Also serves app/agents/tool_definitions.py:schema_context, which looks
-- up per-document column metadata scoped by user_id + source_doc.
-- ---------------------------------------------------------------------------
create table if not exists document_schema_registry (
    id uuid primary key default gen_random_uuid(),
    document_type text not null,
    schema_version text not null,
    field_definitions jsonb not null default '{}'::jsonb,
    user_id uuid,
    source_doc uuid references documents (id) on delete cascade,
    table_name text,
    column_name text,
    description text,
    data_type text,
    created_at timestamptz not null default now()
);

create unique index if not exists document_schema_registry_type_version_idx
    on document_schema_registry (document_type, schema_version);
create index if not exists document_schema_registry_user_source_idx
    on document_schema_registry (user_id, source_doc);

-- ---------------------------------------------------------------------------
-- financial_metrics_view — placeholder, populated once metric extraction ships
-- ---------------------------------------------------------------------------
create or replace view financial_metrics_view
    with (security_invoker = true) -- respect the querying role's RLS, not the view creator's
as
select
    d.id as source_doc,
    d.uploaded_by as user_id,
    null::text as metric_name,
    null::numeric as value,
    null::text as period,
    null::text as unit
from documents d
where false; -- empty placeholder until metric extraction is implemented

-- ---------------------------------------------------------------------------
-- match_document_chunks — pgvector similarity search RPC
--
-- Two calling conventions share this one function:
--   - app/agents/rag_agent.py:retrieve_context calls it user_id-scoped and
--     reads document_id/content/page_number/similarity.
--   - app/agents/tool_definitions.py:vector_search calls it user_id-scoped
--     and reads the CHUNK_ALLOWED_FIELDS names (text/source/page/entity/
--     doc_date/score) after stripping everything else.
--
-- Security: the caller MUST pass user_id. When it is null the function
-- filters to nothing (d.uploaded_by = null is never true) so a forgotten
-- argument cannot turn into a cross-tenant search. rag_agent additionally
-- refuses to call the RPC without a user_id.
-- ---------------------------------------------------------------------------
create or replace function match_document_chunks (
    query_embedding vector(3072),
    match_count int default 6,
    filter_document_ids uuid[] default null,
    user_id uuid default null,
    match_threshold float default 0.0
)
returns table (
    id uuid,
    document_id uuid,
    content text,
    page_number int,
    similarity float,
    text text,
    source text,
    page int,
    entity text,
    doc_date date,
    score float
)
language sql stable
set search_path = public, extensions -- pin against search_path hijacking
as $$
    select
        c.id,
        c.document_id,
        c.content,
        c.page_number,
        1 - (c.embedding::halfvec(3072) <=> query_embedding::halfvec(3072)) as similarity,
        c.content as text,
        d.filename as source,
        c.page_number as page,
        d.entity,
        d.doc_date,
        1 - (c.embedding::halfvec(3072) <=> query_embedding::halfvec(3072)) as score
    from document_chunks c
    join documents d on d.id = c.document_id
    where d.status = 'indexed'
        and (filter_document_ids is null or c.document_id = any (filter_document_ids))
        and d.uploaded_by = match_document_chunks.user_id
        and (1 - (c.embedding::halfvec(3072) <=> query_embedding::halfvec(3072))) >= match_threshold
    order by c.embedding::halfvec(3072) <=> query_embedding::halfvec(3072)
    limit match_count;
$$;

-- ---------------------------------------------------------------------------
-- Row Level Security
-- ---------------------------------------------------------------------------
alter table documents enable row level security;
alter table document_chunks enable row level security;
alter table audit_log enable row level security;
alter table review_queue enable row level security;
alter table eval_results enable row level security;
alter table document_schema_registry enable row level security;

-- Service role (backend) has full access; the API server always connects
-- with the Supabase service key, never a browser-exposed anon key.
create policy service_role_all_documents on documents
    for all using (auth.role() = 'service_role') with check (auth.role() = 'service_role');
create policy service_role_all_document_chunks on document_chunks
    for all using (auth.role() = 'service_role') with check (auth.role() = 'service_role');
create policy service_role_all_review_queue on review_queue
    for all using (auth.role() = 'service_role') with check (auth.role() = 'service_role');
create policy service_role_all_eval_results on eval_results
    for all using (auth.role() = 'service_role') with check (auth.role() = 'service_role');
create policy service_role_all_document_schema_registry on document_schema_registry
    for all using (auth.role() = 'service_role') with check (auth.role() = 'service_role');

-- audit_log is append-only at the RLS level too: service role may
-- insert/select, nobody may update or delete rows.
create policy service_role_insert_audit_log on audit_log
    for insert with check (auth.role() = 'service_role');
create policy service_role_select_audit_log on audit_log
    for select using (auth.role() = 'service_role');

-- ---------------------------------------------------------------------------
-- audit_log immutability trigger
--
-- RLS is not enough here: the backend connects with the service role, which
-- bypasses RLS entirely. This trigger blocks UPDATE/DELETE for EVERY role,
-- making the audit trail tamper-evident even against a compromised backend
-- or a leaked service key. Only a deliberate migration (trigger dropped by
-- a DBA) can rewrite history.
-- ---------------------------------------------------------------------------
create or replace function prevent_audit_log_mutation()
returns trigger
language plpgsql
as $$
begin
    raise exception 'audit_log is append-only: % is not permitted', tg_op;
end;
$$;

drop trigger if exists audit_log_immutable on audit_log;
create trigger audit_log_immutable
before update or delete on audit_log
for each row execute function prevent_audit_log_mutation();

-- ---------------------------------------------------------------------------
-- storage: audit-evidence bucket (referenced by docs/v2-scope.md; files are
-- written by the ingestion pipeline once evidence export ships)
-- ---------------------------------------------------------------------------
insert into storage.buckets (id, name, public, file_size_limit, allowed_mime_types)
values (
    'audit-evidence',
    'audit-evidence',
    false,
    26214400,
    array['application/pdf']
)
on conflict (id) do update
set public = excluded.public,
    file_size_limit = excluded.file_size_limit,
    allowed_mime_types = excluded.allowed_mime_types;

-- ===========================================================================
-- Increment 002 — span model (audit-grade citations)
-- ===========================================================================
-- Every chunk becomes a citable span: (document id, version, page, character
-- range, content hash) plus a deterministic span_id. See app/cite/spans.py;
-- the span_id formula below MUST match span_id_for() there:
--     sha256(document_id|version|chunk_index|content_hash) hex, first 32 chars
-- Chunks ingested before this increment are backfilled with content_hash and
-- span_id. Their character offsets are unknown (NULL) until the document is
-- re-ingested; text and hash remain verifiable.
-- Deploy note: ship the app version that writes these columns before, or
-- together with, this migration — span_id/content_hash become NOT NULL.

alter table documents
    add column if not exists version int not null default 1;

alter table document_chunks
    add column if not exists span_id text,
    add column if not exists char_start int,
    add column if not exists char_end int,
    add column if not exists content_hash text;

update document_chunks
set content_hash = encode(sha256(convert_to(content, 'UTF8')), 'hex')
where content_hash is null;

update document_chunks c
set span_id = substr(
    encode(
        sha256(convert_to(
            c.document_id::text || '|' || d.version::text || '|' ||
            c.chunk_index::text || '|' || c.content_hash,
            'UTF8'
        )),
        'hex'
    ),
    1, 32
)
from documents d
where d.id = c.document_id and c.span_id is null;

alter table document_chunks
    alter column span_id set not null,
    alter column content_hash set not null;

create unique index if not exists document_chunks_span_id_idx
    on document_chunks (span_id);

do $$
begin
    if not exists (
        select 1 from pg_constraint where conname = 'document_chunks_span_range_chk'
    ) then
        alter table document_chunks
            add constraint document_chunks_span_range_chk
            check (
                (char_start is null and char_end is null)
                or (char_start is not null and char_end is not null
                    and char_start >= 0 and char_end > char_start)
            );
    end if;
end
$$;

-- match_document_chunks now also returns the span fields. The return type
-- changes, so the function must be dropped first (CREATE OR REPLACE cannot).
drop function if exists match_document_chunks (vector, int, uuid[], uuid, double precision);

create function match_document_chunks (
    query_embedding vector(3072),
    match_count int default 6,
    filter_document_ids uuid[] default null,
    user_id uuid default null,
    match_threshold float default 0.0
)
returns table (
    id uuid,
    document_id uuid,
    content text,
    page_number int,
    similarity float,
    text text,
    source text,
    page int,
    entity text,
    doc_date date,
    score float,
    span_id text,
    version int,
    char_start int,
    char_end int,
    content_hash text
)
language sql stable
set search_path = public, extensions
as $$
    select
        c.id,
        c.document_id,
        c.content,
        c.page_number,
        1 - (c.embedding::halfvec(3072) <=> query_embedding::halfvec(3072)) as similarity,
        c.content as text,
        d.filename as source,
        c.page_number as page,
        d.entity,
        d.doc_date,
        1 - (c.embedding::halfvec(3072) <=> query_embedding::halfvec(3072)) as score,
        c.span_id,
        d.version,
        c.char_start,
        c.char_end,
        c.content_hash
    from document_chunks c
    join documents d on d.id = c.document_id
    where d.status = 'indexed'
        and (filter_document_ids is null or c.document_id = any (filter_document_ids))
        and d.uploaded_by = match_document_chunks.user_id
        and (1 - (c.embedding::halfvec(3072) <=> query_embedding::halfvec(3072))) >= match_threshold
    order by c.embedding::halfvec(3072) <=> query_embedding::halfvec(3072)
    limit match_count;
$$;

-- ===========================================================================
-- Increment 003 — hash-chained audit log
-- ===========================================================================
-- One row per answered or refused question. Each row stores the previous
-- row's hash; entry_hash = sha256(prev_hash || E'\n' || canonical). See
-- app/audit/chain.py (the application computes the hashes; `canonical` is
-- the exact string that was hashed, kept beside the queryable jsonb payload
-- so verification never depends on Postgres JSON re-serialisation).
--
-- * prev_hash is UNIQUE: two concurrent writers cannot fork the chain; the
--   loser's insert fails with 23505 and the app re-reads the head and retries.
-- * seq is an identity column. Failed/retried inserts may leave gaps in seq;
--   gaps are normal. Integrity is the hash linkage, not seq continuity.
-- * UPDATE, DELETE and TRUNCATE are blocked for EVERY role (including the
--   service role, which bypasses RLS) by triggers, same as audit_log.
-- * The table records references and hashes, not raw document text.

create table if not exists audit_chain (
    seq bigint generated always as identity primary key,
    prev_hash text not null unique,
    entry_hash text not null unique,
    canonical text not null,
    payload jsonb not null,
    user_id text,
    created_at timestamptz not null default now(),
    constraint audit_chain_hash_format_chk check (
        prev_hash ~ '^[0-9a-f]{64}$' and entry_hash ~ '^[0-9a-f]{64}$'
    ),
    constraint audit_chain_not_self_linked_chk check (prev_hash <> entry_hash)
);

create index if not exists audit_chain_user_seq_idx on audit_chain (user_id, seq desc);

alter table audit_chain enable row level security;

drop policy if exists service_role_insert_audit_chain on audit_chain;
create policy service_role_insert_audit_chain on audit_chain
    for insert with check (auth.role() = 'service_role');

drop policy if exists service_role_select_audit_chain on audit_chain;
create policy service_role_select_audit_chain on audit_chain
    for select using (auth.role() = 'service_role');

create or replace function prevent_audit_chain_mutation()
returns trigger
language plpgsql
set search_path = public
as $$
begin
    raise exception 'audit_chain is append-only: % is not permitted', tg_op;
end;
$$;

drop trigger if exists audit_chain_immutable on audit_chain;
create trigger audit_chain_immutable
before update or delete on audit_chain
for each row execute function prevent_audit_chain_mutation();

drop trigger if exists audit_chain_no_truncate on audit_chain;
create trigger audit_chain_no_truncate
before truncate on audit_chain
for each statement execute function prevent_audit_chain_mutation();
-- The UI has no organization selector. Each account has one current review
-- organization. Queue rows retain their organization when a member moves.
create table public.organizations (
    id uuid primary key default gen_random_uuid(),
    name text not null
);
create table public.organization_members (
    user_id uuid primary key references auth.users(id) on delete cascade,
    organization_id uuid not null references public.organizations(id),
    role text not null check (role in ('member', 'reviewer'))
);
alter table public.organizations enable row level security;
alter table public.organization_members enable row level security;
revoke all on public.organizations, public.organization_members from public, anon, authenticated;
grant select, insert, update, delete on public.organizations, public.organization_members to service_role;

-- Legacy rows have unknown provenance. Keep them outside all reviewer queues
-- until an operator verifies and sets their historical organization.
alter table public.review_queue add column organization_id uuid references public.organizations(id);
create index review_queue_org_status_idx on public.review_queue (organization_id, status, created_at);

create function public.assign_review_organization() returns trigger
language plpgsql set search_path = '' as $$
begin
    select organization_id into new.organization_id from public.organization_members
    where user_id = new.user_id::uuid for share;
    if not found then
        raise sqlstate 'PT403' using message = 'Organization membership required for review';
    end if;
    return new;
end;
$$;
create trigger assign_review_organization before insert on public.review_queue
for each row execute function public.assign_review_organization();

create function public.reviewer_organization(actor uuid) returns uuid
language plpgsql set search_path = '' as $$
declare
    org uuid;
begin
    select organization_id into org from public.organization_members
    where user_id = actor and role = 'reviewer' for share;
    if not found then
        raise sqlstate 'PT403' using message = 'Reviewer role required';
    end if;
    return org;
end;
$$;

create function public.visible_review_items(actor uuid) returns setof public.review_queue
language plpgsql set search_path = '' as $$
declare
    org uuid := public.reviewer_organization(actor);
begin
    return query select q.* from public.review_queue q
    where q.organization_id = org and q.user_id <> actor::text;
end;
$$;

create function public.decide_review_item(actor uuid, item uuid, decision text,
    notes text default null, corrected_answer text default null)
returns setof public.review_queue language plpgsql set search_path = '' as $$
declare
    org uuid := public.reviewer_organization(actor);
    reviewed public.review_queue;
begin
    select * into reviewed from public.review_queue
    where id = item and organization_id = org and user_id <> actor::text for update;
    if not found then
        raise sqlstate 'PT404' using message = 'Review item not found';
    end if;
    if reviewed.status <> 'pending' then
        raise sqlstate 'PT409' using message = 'Review item already decided';
    end if;
    if decision not in ('approve', 'reject', 'override') or decision is null
        or (decision = 'override' and nullif(trim(corrected_answer), '') is null) then
        raise exception 'Invalid review decision';
    end if;
    update public.review_queue set
        status = case decision when 'approve' then 'approved' when 'reject' then 'rejected' else 'overridden' end,
        reviewer_id = actor::text, reviewer_action = decision, reviewed_at = now(),
        reviewer_notes = notes, override_answer = case when decision = 'override' then corrected_answer end
    where id = item returning * into reviewed;
    insert into public.audit_log (session_id, user_id, query, answer, confidence_score,
        prompt_version, model_name, trace_id, status, review_item_id)
    values (reviewed.session_id, actor::text, '[REVIEW ACTION] item_id=' || item, reviewed.override_answer,
        1, 'human-review', 'human', gen_random_uuid()::text, 'review_' || decision, item);
    return next reviewed;
end;
$$;

-- The actor parameter is supplied only by the API after token verification.
revoke all on function public.assign_review_organization(), public.reviewer_organization(uuid),
    public.visible_review_items(uuid), public.decide_review_item(uuid, uuid, text, text, text)
    from public, anon, authenticated;
grant execute on function public.reviewer_organization(uuid), public.visible_review_items(uuid),
    public.decide_review_item(uuid, uuid, text, text, text) to service_role;
-- Some existing AuditSys databases have the span_model migration. Their
-- chunk columns are required, while the baseline ingestion client sends
-- document_id, chunk_index and content. Preserve the original span algorithm.
do $migration$
begin
    if not exists (
        select 1 from information_schema.columns
        where table_schema = 'public' and table_name = 'document_chunks' and column_name = 'span_id'
    ) then
        return;
    end if;

    create function public.supply_missing_chunk_span() returns trigger
    language plpgsql set search_path = '' as $body$
    declare
        doc_version integer;
    begin
        if new.content_hash is null then
            new.content_hash := encode(sha256(convert_to(new.content, 'UTF8')), 'hex');
        end if;
        if new.span_id is null then
            select version into strict doc_version from public.documents where id = new.document_id;
            new.span_id := substr(encode(sha256(convert_to(
                new.document_id::text || '|' || doc_version::text || '|' ||
                new.chunk_index::text || '|' || new.content_hash, 'UTF8'
            )), 'hex'), 1, 32);
        end if;
        return new;
    end;
    $body$;

    revoke all on function public.supply_missing_chunk_span() from public, anon, authenticated;
    create trigger supply_missing_chunk_span before insert on public.document_chunks
    for each row when (new.span_id is null or new.content_hash is null)
    execute function public.supply_missing_chunk_span();
end;
$migration$;
-- Preserve historical summaries without inferring an owner or scoring method.
alter table public.eval_results
    add column user_id uuid,
    add column mode text check (mode in ('live', 'precomputed')),
    add column pipeline text,
    add column scoring_method text,
    add column scores jsonb,
    add column baselines jsonb,
    add column passed boolean,
    add constraint live_eval_requires_user check (mode <> 'live' or user_id is not null);

create index eval_results_user_created_idx on public.eval_results (user_id, created_at desc);
