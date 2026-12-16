# Migrations

## 001_worker_infrastructure.sql

Additive only. It creates:

- `worker_state` — persistent cursor/status/stats per worker.
- `worker_failures` — per-record retry ledger.
- `tmdb_cache` — portable TMDB response cache.
- `SECURITY DEFINER` RPCs for checkpointing, reads, reason updates, the
  failure ledger, and the cache.

It does **not** alter existing tables, RLS policies, grants, triggers, or the
existing `move_unmatched_share_to_movie` RPC.

### Why

GitHub Actions runners are ephemeral. The checkpoint must live in Supabase so a
failed or cancelled run resumes from the last committed batch. Direct table
access is blocked (RLS with no policies; `service_role` has no table grants), so
the worker uses definer functions instead of weakening security.

### How to apply

Supabase Dashboard → SQL Editor → paste the file contents → Run.

Or with the Supabase CLI:

```bash
supabase db execute --file migrations/001_worker_infrastructure.sql
```

### Verify

```sql
select worker_name, cursor_id, status from public.worker_state;
select proname from pg_proc
where pronamespace = 'public'::regnamespace and proname like 'worker_%';
```

### Rollback

Only if you need to remove the worker:

```sql
drop function if exists public.tmdb_cache_put(jsonb);
drop function if exists public.tmdb_cache_get(text[]);
drop function if exists public.worker_list_failures(integer);
drop function if exists public.worker_clear_failure(text);
drop function if exists public.worker_record_failure(text, jsonb, text, integer);
drop function if exists public.worker_mark_unmatched(text, text);
drop function if exists public.worker_counts(text[]);
drop function if exists public.worker_fetch_by_keys(text[]);
drop function if exists public.worker_fetch_batch(bigint, integer, text[]);
drop function if exists public.worker_set_state(text, bigint, text, jsonb, text);
drop function if exists public.worker_get_state(text);
drop table if exists public.tmdb_cache;
drop table if exists public.worker_failures;
drop table if exists public.worker_state;
```

This rollback does not touch any existing table or share data.
