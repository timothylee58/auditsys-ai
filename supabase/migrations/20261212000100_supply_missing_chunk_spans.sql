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
