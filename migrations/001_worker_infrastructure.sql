-- 001_worker_infrastructure.sql
--
-- ADDITIVE ONLY.
-- This migration does not alter, drop, or truncate any existing table,
-- policy, grant, trigger, or RPC. It only adds:
--   * worker_state   - persistent checkpoint (one row per worker)
--   * worker_failures - per-record retry ledger
--   * tmdb_cache     - portable TMDB response cache
--   * SECURITY DEFINER functions used by the worker
--
-- Why a table is required:
--   GitHub Actions runners are ephemeral. A checkpoint stored only in the
--   runner filesystem or in an artifact would be lost between scheduled runs.
--   The cursor must live in Supabase so a crashed or cancelled run resumes
--   exactly where it stopped.
--
-- Security model:
--   RLS is enabled on all three new tables and NO policies are created.
--   anon/authenticated receive no privileges. service_role receives no
--   direct table privileges either: all access goes through the
--   SECURITY DEFINER functions below, which are executable only by
--   service_role. Existing objects are untouched.

begin;

-- ---------------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------------

create table if not exists public.worker_state (
    worker_name text primary key,
    cursor_id   bigint not null default 0 check (cursor_id >= 0),
    status      text not null default 'idle'
                check (status in ('idle', 'running', 'paused', 'interrupted', 'completed', 'error')),
    stats       jsonb not null default '{}'::jsonb,
    last_run_id text,
    updated_at  timestamptz not null default now()
);

create table if not exists public.worker_failures (
    share_key  text primary key,
    payload    jsonb not null,
    attempts   integer not null default 0 check (attempts >= 0),
    last_error text,
    permanent  boolean not null default false,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);

create index if not exists worker_failures_retry_idx
    on public.worker_failures (permanent, attempts, updated_at);

create table if not exists public.tmdb_cache (
    cache_key  text primary key,
    payload    jsonb not null,
    created_at timestamptz not null default now()
);

alter table public.worker_state enable row level security;
alter table public.worker_failures enable row level security;
alter table public.tmdb_cache enable row level security;

revoke all on public.worker_state from public, anon, authenticated;
revoke all on public.worker_failures from public, anon, authenticated;
revoke all on public.tmdb_cache from public, anon, authenticated;

-- service_role intentionally receives no direct table grants.
-- Access is only through the SECURITY DEFINER functions below.

-- ---------------------------------------------------------------------------
-- Checkpoint state
-- ---------------------------------------------------------------------------

create or replace function public.worker_get_state(p_worker text)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v public.worker_state%rowtype;
begin
    select * into v from public.worker_state where worker_name = p_worker;
    if not found then
        return jsonb_build_object(
            'worker_name', p_worker,
            'cursor_id', 0,
            'status', 'idle',
            'stats', '{}'::jsonb,
            'last_run_id', null,
            'updated_at', null
        );
    end if;
    return to_jsonb(v);
end;
$$;

create or replace function public.worker_set_state(
    p_worker text,
    p_cursor bigint,
    p_status text,
    p_stats jsonb,
    p_run_id text
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v public.worker_state%rowtype;
begin
    if p_status not in ('idle', 'running', 'paused', 'interrupted', 'completed', 'error') then
        raise exception 'invalid worker status: %', p_status;
    end if;

    insert into public.worker_state as ws (worker_name, cursor_id, status, stats, last_run_id, updated_at)
    values (p_worker, greatest(coalesce(p_cursor, 0), 0), p_status, coalesce(p_stats, '{}'::jsonb), p_run_id, now())
    on conflict (worker_name) do update set
        cursor_id   = greatest(ws.cursor_id, excluded.cursor_id),
        status      = excluded.status,
        stats       = excluded.stats,
        last_run_id = excluded.last_run_id,
        updated_at  = now()
    returning * into v;

    return to_jsonb(v);
end;
$$;

-- ---------------------------------------------------------------------------
-- Reads
-- ---------------------------------------------------------------------------

create or replace function public.worker_fetch_batch(
    p_after_id bigint,
    p_limit integer,
    p_reasons text[]
)
returns jsonb
language sql
security definer
set search_path = public, pg_temp
as $$
    select coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb)
    from (
        select id, share_key, share_url, source_name, cleaned_title, uploader, reason
        from public.unmatched_shares
        where id > coalesce(p_after_id, 0)
          and reason = any (p_reasons)
        order by id asc
        limit least(greatest(coalesce(p_limit, 100), 1), 500)
    ) x;
$$;

create or replace function public.worker_fetch_by_keys(p_keys text[])
returns jsonb
language sql
security definer
set search_path = public, pg_temp
as $$
    select coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb)
    from (
        select id, share_key, share_url, source_name, cleaned_title, uploader, reason
        from public.unmatched_shares
        where share_key = any (p_keys)
    ) x;
$$;

create or replace function public.worker_counts(p_reasons text[])
returns jsonb
language sql
security definer
set search_path = public, pg_temp
as $$
    select jsonb_build_object(
        'total_unmatched', (select count(*) from public.unmatched_shares),
        'eligible', (
            select count(*) from public.unmatched_shares
            where reason = any (p_reasons)
        ),
        'by_reason', (
            select coalesce(jsonb_object_agg(reason, c), '{}'::jsonb)
            from (
                select coalesce(reason, '(null)') as reason, count(*)::int as c
                from public.unmatched_shares
                group by reason
            ) r
        ),
        'max_id', (select coalesce(max(id), 0) from public.unmatched_shares)
    );
$$;

-- ---------------------------------------------------------------------------
-- Reason updates (only allow the worker's known reason vocabulary)
-- ---------------------------------------------------------------------------

create or replace function public.worker_mark_unmatched(p_share_key text, p_reason text)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_id bigint;
begin
    if p_reason not in (
        'unidentifiable_name',
        'ambiguous_or_low_confidence',
        'tmdb_no_results',
        'tmdb_details_error',
        'tmdb_missing_id',
        'year_mismatch',
        'details_title_mismatch'
    ) then
        return jsonb_build_object('status', 'invalid_reason');
    end if;

    update public.unmatched_shares
    set reason = p_reason
    where share_key = p_share_key
    returning id into v_id;

    if v_id is null then
        return jsonb_build_object('status', 'not_found');
    end if;

    return jsonb_build_object('status', 'updated', 'id', v_id);
end;
$$;

-- ---------------------------------------------------------------------------
-- Per-record failure ledger
-- ---------------------------------------------------------------------------

create or replace function public.worker_record_failure(
    p_share_key text,
    p_payload jsonb,
    p_error text,
    p_max_attempts integer
)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
declare
    v_max integer := least(greatest(coalesce(p_max_attempts, 5), 1), 20);
    v public.worker_failures%rowtype;
begin
    insert into public.worker_failures as wf (share_key, payload, attempts, last_error, permanent, updated_at)
    values (p_share_key, coalesce(p_payload, '{}'::jsonb), 1, left(coalesce(p_error, ''), 2000), (1 >= v_max), now())
    on conflict (share_key) do update set
        payload    = excluded.payload,
        attempts   = wf.attempts + 1,
        last_error = left(excluded.last_error, 2000),
        permanent  = (wf.attempts + 1) >= v_max,
        updated_at = now()
    returning * into v;

    return jsonb_build_object(
        'status', 'recorded',
        'attempts', v.attempts,
        'permanent', v.permanent
    );
end;
$$;

create or replace function public.worker_clear_failure(p_share_key text)
returns jsonb
language sql
security definer
set search_path = public, pg_temp
as $$
    with deleted as (
        delete from public.worker_failures where share_key = p_share_key returning 1
    )
    select jsonb_build_object('status', case when exists (select 1 from deleted) then 'cleared' else 'not_found' end);
$$;

create or replace function public.worker_list_failures(p_limit integer)
returns jsonb
language sql
security definer
set search_path = public, pg_temp
as $$
    select coalesce(jsonb_agg(to_jsonb(x)), '[]'::jsonb)
    from (
        select share_key, payload, attempts, last_error, permanent, updated_at
        from public.worker_failures
        where permanent = false
        order by attempts asc, updated_at asc
        limit least(greatest(coalesce(p_limit, 100), 1), 500)
    ) x;
$$;

-- ---------------------------------------------------------------------------
-- TMDB cache
-- ---------------------------------------------------------------------------

create or replace function public.tmdb_cache_get(p_keys text[])
returns jsonb
language sql
security definer
set search_path = public, pg_temp
as $$
    select coalesce(jsonb_object_agg(cache_key, payload), '{}'::jsonb)
    from public.tmdb_cache
    where cache_key = any (p_keys);
$$;

create or replace function public.tmdb_cache_put(p_entries jsonb)
returns jsonb
language plpgsql
security definer
set search_path = public, pg_temp
as $$
begin
    insert into public.tmdb_cache (cache_key, payload)
    select entry ->> 'key', entry -> 'payload'
    from jsonb_array_elements(coalesce(p_entries, '[]'::jsonb)) as entry
    where entry ? 'key'
      and entry ? 'payload'
      and entry -> 'payload' <> 'null'::jsonb
    on conflict (cache_key) do update set
        payload = excluded.payload,
        created_at = now();

    return jsonb_build_object('status', 'ok');
end;
$$;

-- ---------------------------------------------------------------------------
-- Function privileges: service_role only
-- ---------------------------------------------------------------------------

revoke all on function public.worker_get_state(text) from public, anon, authenticated;
revoke all on function public.worker_set_state(text, bigint, text, jsonb, text) from public, anon, authenticated;
revoke all on function public.worker_fetch_batch(bigint, integer, text[]) from public, anon, authenticated;
revoke all on function public.worker_fetch_by_keys(text[]) from public, anon, authenticated;
revoke all on function public.worker_counts(text[]) from public, anon, authenticated;
revoke all on function public.worker_mark_unmatched(text, text) from public, anon, authenticated;
revoke all on function public.worker_record_failure(text, jsonb, text, integer) from public, anon, authenticated;
revoke all on function public.worker_clear_failure(text) from public, anon, authenticated;
revoke all on function public.worker_list_failures(integer) from public, anon, authenticated;
revoke all on function public.tmdb_cache_get(text[]) from public, anon, authenticated;
revoke all on function public.tmdb_cache_put(jsonb) from public, anon, authenticated;

grant execute on function public.worker_get_state(text) to service_role;
grant execute on function public.worker_set_state(text, bigint, text, jsonb, text) to service_role;
grant execute on function public.worker_fetch_batch(bigint, integer, text[]) to service_role;
grant execute on function public.worker_fetch_by_keys(text[]) to service_role;
grant execute on function public.worker_counts(text[]) to service_role;
grant execute on function public.worker_mark_unmatched(text, text) to service_role;
grant execute on function public.worker_record_failure(text, jsonb, text, integer) to service_role;
grant execute on function public.worker_clear_failure(text) to service_role;
grant execute on function public.worker_list_failures(integer) to service_role;
grant execute on function public.tmdb_cache_get(text[]) to service_role;
grant execute on function public.tmdb_cache_put(jsonb) to service_role;

-- Default checkpoint row for the configured worker.
insert into public.worker_state (worker_name)
values ('unmatched_enrichment')
on conflict (worker_name) do nothing;

commit;
