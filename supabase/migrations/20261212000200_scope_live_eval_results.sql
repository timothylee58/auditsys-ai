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
