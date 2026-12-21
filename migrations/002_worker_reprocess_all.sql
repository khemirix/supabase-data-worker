-- 002_worker_reprocess_all.sql
--
-- ADDITIVE BEHAVIOR EXTENSION FOR MANUAL FULL-REPROCESSING.
--
-- This migration does not create, alter, drop, or truncate any table, policy,
-- grant, trigger, or row. It does not touch the existing
-- move_unmatched_share_to_movie RPC, the checkpoint RPCs, the failure-ledger
-- RPCs, or the TMDB cache RPCs.
--
-- It replaces exactly two read RPCs from 001_worker_infrastructure.sql using
-- CREATE OR REPLACE with their existing signatures, language, SECURITY
-- DEFINER, and search_path protections:
--   * public.worker_fetch_batch(bigint, integer, text[])
--   * public.worker_counts(text[])
--
-- New behavior: when p_reasons contains the wildcard '*', both functions
-- include/count every row in public.unmatched_shares regardless of reason,
-- including rows whose reason IS NULL. The effective predicate is:
--
--   '*' = ANY(COALESCE(p_reasons, ARRAY[]::text[]))
--   OR reason = ANY(COALESCE(p_reasons, ARRAY[]::text[]))
--
-- Normal behavior is unchanged: without '*', only reason = ANY(p_reasons)
-- rows are returned/counted. Ordering (id asc) and batch pagination
-- (id > p_after_id, limit clamped to 1..500) are unchanged.
--
-- This migration must be applied in Supabase before using the
-- `scope=all` GitHub Actions option. Nothing here is applied automatically.

begin;

-- ---------------------------------------------------------------------------
-- worker_fetch_batch: same signature, wildcard-aware reason filter.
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
          and (
                '*' = any (coalesce(p_reasons, array[]::text[]))
                or reason = any (coalesce(p_reasons, array[]::text[]))
          )
        order by id asc
        limit least(greatest(coalesce(p_limit, 100), 1), 500)
    ) x;
$$;

-- ---------------------------------------------------------------------------
-- worker_counts: same signature, wildcard-aware "eligible" count.
-- total_unmatched, by_reason, and max_id are intentionally unchanged.
-- ---------------------------------------------------------------------------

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
            where '*' = any (coalesce(p_reasons, array[]::text[]))
               or reason = any (coalesce(p_reasons, array[]::text[]))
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
-- Preserve the exact privileges from migration 001: service_role only.
-- CREATE OR REPLACE keeps existing ACLs in PostgreSQL; restating them makes
-- the invariant explicit and does not grant anything to anon/authenticated.
-- ---------------------------------------------------------------------------

revoke all on function public.worker_fetch_batch(bigint, integer, text[]) from public, anon, authenticated;
revoke all on function public.worker_counts(text[]) from public, anon, authenticated;

grant execute on function public.worker_fetch_batch(bigint, integer, text[]) to service_role;
grant execute on function public.worker_counts(text[]) to service_role;

commit;
