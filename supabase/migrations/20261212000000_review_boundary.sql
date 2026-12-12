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
