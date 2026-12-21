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

## 002_worker_reprocess_all.sql

Optional for the scheduled worker; **required before using the GitHub Actions
`scope=all` option**. It does not create, alter, drop, or truncate any table,
policy, grant, trigger, or row. It does not touch any RPC other than:

- `worker_fetch_batch(bigint, integer, text[])`
- `worker_counts(text[])`

Both are replaced with `CREATE OR REPLACE` using their exact existing
signatures, `SECURITY DEFINER`, and `set search_path = public, pg_temp`. When
`p_reasons` contains `'*'`, they include/count every row in
`public.unmatched_shares` regardless of `reason`, including `reason IS NULL`.
Without the wildcard, behavior is identical to migration 001. Ordering and
pagination are unchanged, and the existing `service_role`-only grants/revokes
are restated unchanged.

### How to apply

Supabase Dashboard → SQL Editor → paste the file contents → Run.

```bash
supabase db execute --file migrations/002_worker_reprocess_all.sql
```

Nothing is applied automatically by this repository or by GitHub Actions. Do
not apply it to a production database until you have reviewed the change.

### Verify

```sql
select worker_fetch_batch(0, 5, array['*']) as wildcard_batch;
select worker_counts(array['*']) as wildcard_counts;
select worker_fetch_batch(0, 5, array['tmdb_not_identified_no_api_key']) as normal_batch;
```

### Rollback

Re-run the two `CREATE OR REPLACE` statements from
`001_worker_infrastructure.sql` to restore the original read RPCs. No data is
affected. The worker-wide rollback below also removes these functions.

### Rollback (full worker)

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
