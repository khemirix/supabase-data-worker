# Khemirix Supabase Data Worker

A resumable, idempotent enrichment worker for FebBox share records. It cleans
titles, matches them against TMDB, and moves confident matches into
`febbox_shares` through the existing atomic RPC
`public.move_unmatched_share_to_movie`.

The worker runs for free on **GitHub Actions** (public repository), with
checkpointing in Supabase so a cancelled or failed run resumes exactly where it
stopped.

## Safety guarantees

- Only records whose `reason` is configured (default
  `tmdb_not_identified_no_api_key`) are processed. Other categories are never
  touched.
- Every move uses the existing atomic, idempotent RPC. There is no direct table
  write path.
- Records are never deleted outside a successful RPC move.
- A failed record is isolated in a failure ledger; it cannot abort a batch.
- The checkpoint cursor only moves forward and is saved after every batch.
- A scheduled run with no eligible rows and no retryable failures is a
  **read-only no-op**: it exits successfully, leaves the cursor unchanged, and
  writes nothing to `worker_state`, `worker_failures`, `tmdb_cache`, or the
  movie/share tables. New eligible rows are picked up on the next run.
- Temporary Supabase or TMDB errors fail the run or enter the failure ledger;
  they are never interpreted as an empty queue.
- No secret is written to disk, committed, or logged. The worker redacts
  `api_key`, bearer tokens, and `sb_secret_*` values.
- The additive migration does **not** modify existing tables, RLS, grants,
  triggers, or RPCs.

## Why RPC-only access

The existing tables have RLS enabled with no policies, and `service_role` has
only `TRIGGER/REFERENCES/TRUNCATE` grants. Direct REST reads/writes therefore
return:

```
403 · 42501 · permission denied for table unmatched_shares
```

Rather than weaken security by granting table privileges, the worker uses
additive `SECURITY DEFINER` functions for reads, reason updates, checkpoints,
the failure ledger, and the TMDB cache. The existing
`move_unmatched_share_to_movie` RPC is reused unchanged.

## Repository layout

```
supabase-data-worker/
├── worker/
│   ├── main.py              # modes, batch loop, run report
│   ├── cleaner.py           # proven title cleaning (ported)
│   ├── tmdb_matcher.py      # scoring + conservative confidence rules
│   ├── supabase_client.py   # RPC HTTP client
│   ├── database_writer.py   # RPC payloads, idempotency, failure ledger
│   ├── checkpoint.py        # cursor state + run stats
│   ├── cache.py             # repo seed + Supabase cache
│   ├── http.py              # timeouts, retries, backoff
│   ├── validators.py        # URL/record/match validation
│   ├── logging_utils.py     # structured JSON logs + redaction
│   └── config.py            # env config + secret masking
├── tests/                   # 81 offline tests (no network)
├── migrations/
│   └── 001_worker_infrastructure.sql
├── scripts/
│   └── export_cache_seed.py
├── seed/
│   └── tmdb_cache.jsonl.gz  # 4,630 public TMDB payloads from the old cache
├── .github/workflows/worker.yml
├── requirements.txt
├── requirements-dev.txt
└── .env.example
```

## Database migration (additive, must be applied once)

The worker needs three new tables and their RPCs. **Nothing is applied
automatically.** Review `migrations/001_worker_infrastructure.sql`, then apply
it in the Supabase SQL editor or with the Supabase CLI.

What it adds:

| Object | Purpose |
|---|---|
| `worker_state` | cursor, status, last run stats (one row per worker) |
| `worker_failures` | per-record retry ledger with attempt counts |
| `tmdb_cache` | persistent cache for new TMDB lookups |
| `worker_get_state` / `worker_set_state` | checkpoint RPCs |
| `worker_fetch_batch` / `worker_fetch_by_keys` / `worker_counts` | read RPCs |
| `worker_mark_unmatched` | reason updates with a fixed vocabulary |
| `worker_record_failure` / `worker_clear_failure` / `worker_list_failures` | failure ledger RPCs |
| `tmdb_cache_get` / `tmdb_cache_put` | cache RPCs |

Security:

- RLS is enabled on the three new tables with **no policies**.
- `anon` and `authenticated` receive no privileges.
- `service_role` has no direct table grants; it can only execute the functions.
- Functions use `SECURITY DEFINER` with a fixed `search_path`.
- Existing objects are untouched.

Why a table is required: GitHub Actions runners are ephemeral. A checkpoint in
the runner filesystem or an artifact would be lost between scheduled runs.

Rollback (only if needed): drop the functions and the three new tables. No
existing data is affected.

## Local setup

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
pip install -r requirements.txt -r requirements-dev.txt
copy .env.example .env        # fill in values; never commit .env
pytest -q
```

### Dry run (no writes)

```bash
python -m worker.main
```

with `MODE=dry_run` in `.env`, or `DRY_RUN=true`.

The dry run reads records, performs real TMDB matching, and prints counts plus
a small sample of proposed moves. It performs **no** database writes (no move,
no reason update, no checkpoint, no cache write). It still requires the
read RPCs from the migration.

### Dry run against a local snapshot (no database reads)

```bash
# rows.jsonl: one JSON object per line with id, share_key, share_url,
# source_name, cleaned_title, uploader
MODE=dry_run INPUT_FILE=rows.jsonl python -m worker.main
```

This is useful for reviewing match quality before the migration is applied.
`INPUT_FILE` is rejected outside dry-run mode.

## GitHub Actions setup

1. Create the public repository `khemirix/supabase-data-worker` and push this
   directory as the default branch.
2. In **Settings → Secrets and variables → Actions → New repository secret**,
   add exactly:
   - `SUPABASE_URL` — project URL
   - `SUPABASE_SECRET_KEY` — server-side secret key (`sb_secret_...`)
   - `TMDB_API_KEY` — TMDB v3 API key (a v4 read token is also accepted)
3. Do not add a `.env` file to the repository.
4. Apply the migration once (section above).
5. Run the workflow manually with `mode=dry_run` first. Review the job summary.
6. Only then run with `mode=run`.

The workflow:

- runs every 15 minutes at minutes 7, 22, 37, and 52
  (`7,22,37,52 * * * *`), offset from the top of the hour to reduce GitHub
  scheduler delays, and on manual dispatch;
- is permanent: the worker never disables the schedule, and there is no
  automatic shutdown path;
- has a concurrency group so two runs cannot overlap;
- runs the offline tests before the worker;
- has a 30-minute job timeout;
- writes a run summary to the GitHub step summary;
- uses only free GitHub-hosted runners and the existing TMDB API access.

After the initial dry run, leave the workflow enabled. Each scheduled run checks
the database first; once the backlog is empty, it keeps checking for new
eligible rows without modifying any table.

## Modes and inputs

| Mode | Behavior |
|---|---|
| `run` | process and write; blocked while status is `paused` |
| `dry_run` | match only, no writes |
| `pause` | set persisted status to `paused` |
| `resume` | clear `paused` and run |
| `status` | print checkpoint and remaining workload; no writes |

Manual dispatch inputs: `batch_size` (1–500), `max_batches`, `max_records`.
Scheduled runs use the workflow env defaults (`100`, `10`, `1000`).

## Checkpoint and failure handling

- Cursor = highest `unmatched_shares.id` whose batch was committed. It is
  persisted after every batch and never decreases.
- If a run stops mid-batch, the cursor points at the last processed row; the
  next run continues from there.
- A transient failure (429/5xx/timeout/connection reset) is recorded in
  `worker_failures` and retried on the next run, up to
  `FAILURE_MAX_ATTEMPTS` (default 5). Permanent errors are recorded once and
  parked.
- If a move succeeds but the checkpoint write fails, the next run re-reads the
  same id range; the RPC returns `already_moved`, so no duplicate is created.
- `already_moved` and `not_found` are terminal successes, not failures.

## Permanent schedule, discovery, and idle runs

The worker is designed to run forever on the 15-minute schedule.

- **New records are discovered automatically.** The cursor is a monotonic
  `unmatched_shares.id`. The queue query is `id > cursor AND reason = any(...)`.
  New eligible rows receive higher ids, so the first scheduled run after they
  are inserted picks them up, even after the previous backlog reached zero.
- **Idle means read-only.** If the preflight finds no eligible row after the
  cursor and no retryable failure, the run exits `0` without calling
  `worker_set_state`, `worker_mark_unmatched`, `worker_record_failure`,
  `worker_clear_failure`, `tmdb_cache_put`, or any move RPC. The cursor stays
  exactly where it was. No empty/placeholder movie or share rows are created.
- **Temporary errors are not an empty queue.** A failed `worker_fetch_batch`
  fails the run; a failed failure-ledger read also fails the run when there is
  no batch to process. Per-record TMDB errors go to `worker_failures` and are
  retried. Neither path is reported as "zero eligible records".
- **No automatic shutdown.** The worker has no code that disables the workflow.
  Only a manual `gh workflow disable` (or the GitHub UI) stops the schedule.

## Matching rules

The cleaning and scoring code is ported from the existing pipeline without
changing the rules:

- NFKD accent folding, lowercase, `&` → `and`, apostrophes removed.
- Release noise, extensions, `SxxExx`, and `Shared by <uploader>` handled.
- TMDB movie **and** TV search; retry without the year if both are empty.
- A match is accepted only with an exact normalized title match, year
  consistency (off-by-one allowed), and a clear margin over the runner-up.
- Details are fetched before writing; title and year are re-checked.
- Ambiguous, weak, and mismatched candidates stay in `unmatched_shares` with a
  reason.
- Fallback: if the stored `cleaned_title` yields no match, a freshly cleaned
  `source_name` is tried once. This only adds a second attempt; the confidence
  rules are unchanged. (The stored titles are sometimes truncated or still
  contain release noise.)
- Known conservative behavior inherited from the original scoring: a
  near-title candidate can outrank an exact one (for example `Barbarians` vs
  `Barbarian`). The worker then keeps the record unmatched instead of risking
  a wrong move. This is intentional and can be revisited separately.

## Run report

Every run logs a `run_summary` JSON object and, on Actions, a step summary with:

run ID, start/end, records discovered/processed, movie/TV matches, left
unmatched, duplicates, invalid records, temporary/permanent failures, write
successes/failures, checkpoint position, and the next-run recommendation.
Remaining workload is computed from the database, not historical counters.

## Tests

```bash
pytest -q
```

81 offline tests cover cleaning, URL validation, movie/TV matching,
weak-match rejection, duplicates, checkpoint recovery, partial batch failure,
retries/backoff, RPC parameter construction, idempotency, secret redaction,
read-only idle runs, new-record discovery after an idle run, and transient
errors not being mistaken for an empty queue. No test touches the network or
production data.

## Troubleshooting

- `permission denied for table ...` — expected for direct table REST; the
  worker only uses RPCs.
- `Could not find the function public.worker_get_state` — apply
  `migrations/001_worker_infrastructure.sql`.
- `TMDB request failed with status 401` — check `TMDB_API_KEY`.
- Worker exits immediately with `worker_paused` — dispatch `mode=resume`.

## Security notes

- The repository contains no real credentials and no `.env`.
- `.env` is gitignored.
- The TMDB seed contains only public API payloads; the exporter refuses
  credential-like cache keys.
- Logs redact query-string API keys, bearer tokens, and `sb_secret_*` values.
