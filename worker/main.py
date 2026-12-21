"""Worker entry point.

Modes (MODE env var or workflow input):
  run      - process and write (default)
  dry_run  - match only, no writes
  pause    - set the persisted status to paused (scope=eligible only)
  resume   - clear paused status and run (scope=eligible only)
  status   - print checkpoint + remaining workload, no writes (both scopes)

Scopes (SCOPE env var or workflow input):
  eligible - original scheduled-worker behavior; shared checkpoint and ledger
  all      - fresh full scan of every unmatched row, in a per-execution
             checkpoint namespace, with no shared failure-ledger access

Safety:
  * scope=all with mode=run requires CONFIRM_ALL_RUN=true; dry runs do not.
  * pause/resume are rejected for scope=all: each execution's checkpoint is
    unique, so a new dispatch always starts a fresh full scan from id=0.
  * Only configured reasons are touched (default tmdb_not_identified_no_api_key).
  * Every move goes through the existing atomic, idempotent RPC.
  * A failed record is recorded in the failure ledger and never blocks the batch.
  * The cursor is persisted after every batch and only moves forward.
  * All-scope scans never read, clear, or write the shared failure ledger.
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .cache import TmdbCache
from .checkpoint import CheckpointStore, RunStats, WorkerState, state_for_execution
from .cleaner import clean_source_name, normalize_title, prepare_title
from .config import Config, redact_text
from .database_writer import DatabaseWriter
from .http import HttpClient
from .logging_utils import configure_logging
from .supabase_client import SupabaseClient, SupabaseError
from .tmdb_matcher import TMDBClient, TMDBError, pick_best_match
from .validators import (
    RecordValidation,
    deduplicate_rows,
    validate_match,
    validate_record,
)

TRANSIENT_TMDB_STATUSES = {0, 408, 425, 429, 500, 502, 503, 504}


@dataclass
class PreparedRow:
    row: Mapping[str, Any]
    validation: RecordValidation
    title: Optional[str]
    uploader: Optional[str]
    year_hint: Optional[int]
    media_hint: Optional[str]
    alternate_title: Optional[str] = None
    alternate_year_hint: Optional[int] = None


def prepare_row(row: Mapping[str, Any]) -> PreparedRow:
    validation = validate_record(row)
    title, uploader, year_hint, media_hint = prepare_title(
        row.get("cleaned_title"),
        row.get("source_name"),
        row.get("uploader"),
    )
    # Fallback candidate: a fresh clean of source_name. The stored
    # cleaned_title is sometimes truncated or still contains release noise.
    # This is only tried when the stored title produces no usable match.
    fresh = clean_source_name(row.get("source_name") or "")
    alternate = fresh.title
    if alternate and normalize_title(alternate) == normalize_title(title or ""):
        alternate = None
    return PreparedRow(
        row=row,
        validation=validation,
        title=title,
        uploader=uploader,
        year_hint=year_hint,
        media_hint=media_hint,
        alternate_title=alternate,
        alternate_year_hint=fresh.year_hint,
    )


def _row_id(row: Mapping[str, Any]) -> int:
    try:
        return max(0, int(row.get("id") or 0))
    except (TypeError, ValueError):
        return 0


def _record_failure(
    writer: Optional[DatabaseWriter],
    prepared: PreparedRow,
    error: str,
    max_attempts: int,
    dry_run: bool,
    stats: RunStats,
    logger: logging.Logger,
    *,
    use_failure_ledger: bool = True,
) -> None:
    share_key = str(prepared.row.get("share_key") or prepared.validation.share_key or "")
    stats.sample_error(share_key, error)
    # All-scope scanning is explicitly isolated from the shared failure ledger:
    # it never reads, clears, or writes entries owned by the normal worker.
    if dry_run or not use_failure_ledger or writer is None or not share_key:
        return
    try:
        writer.record_failure(share_key, dict(prepared.row), error, max_attempts)
    except Exception as exc:  # failure ledger must never abort the run
        logger.warning(
            "failure_ledger_write_failed",
            extra={"event": "failure_ledger_write_failed", "share_key": share_key, "error": type(exc).__name__},
        )


def process_row(
    prepared: PreparedRow,
    *,
    cfg: Config,
    tmdb: TMDBClient,
    writer: Optional[DatabaseWriter],
    stats: RunStats,
    dry_run: bool,
    logger: logging.Logger,
) -> str:
    """Process one record. Returns a terminal or failure outcome string."""
    row = prepared.row
    share_key = str(row.get("share_key") or prepared.validation.share_key or "")

    if not prepared.validation.ok:
        stats.invalid_records += 1
        logger.warning(
            "invalid_record",
            extra={"event": "invalid_record", "share_key": share_key, "errors": prepared.validation.errors},
        )
        return "invalid"

    if not prepared.title:
        stats.left_unmatched += 1
        stats.count_reason("unidentifiable_name")
        if dry_run:
            stats.would_keep += 1
            return "would_keep"
        assert writer is not None
        try:
            outcome = writer.mark_unmatched(share_key, "unidentifiable_name")
        except SupabaseError as exc:
            stats.write_failures += 1
            if exc.transient:
                stats.temporary_failures += 1
            else:
                stats.permanent_failures += 1
            _record_failure(
                writer, prepared, str(exc),
                1 if not exc.transient else cfg.failure_max_attempts,
                dry_run, stats, logger,
                use_failure_ledger=cfg.use_failure_ledger,
            )
            return "temp_failure" if exc.transient else "perm_failure"
        stats.write_successes += 1
        if outcome.status == "not_found":
            stats.not_found += 1
        return "marked_unmatched"

    used_title = prepared.title
    try:
        result = pick_best_match(tmdb, prepared.title, prepared.year_hint, prepared.media_hint)
        if result.match is None and prepared.alternate_title:
            alternate = pick_best_match(
                tmdb,
                prepared.alternate_title,
                prepared.alternate_year_hint,
                prepared.media_hint,
            )
            if alternate.match is not None:
                result = alternate
                used_title = prepared.alternate_title
            elif result.reason == "tmdb_no_results" and alternate.reason != "tmdb_no_results":
                # Keep the more informative outcome, but never upgrade a
                # weak result into a match here.
                result = alternate
                used_title = prepared.alternate_title
    except TMDBError as exc:
        transient = exc.status in TRANSIENT_TMDB_STATUSES
        if transient:
            stats.temporary_failures += 1
        else:
            stats.permanent_failures += 1
        _record_failure(
            writer, prepared, str(exc),
            cfg.failure_max_attempts if transient else 1,
            dry_run, stats, logger,
            use_failure_ledger=cfg.use_failure_ledger,
        )
        logger.warning(
            "tmdb_error",
            extra={"event": "tmdb_error", "share_key": share_key, "status": exc.status, "transient": transient},
        )
        return "temp_failure" if transient else "perm_failure"

    if result.match is None:
        reason = result.reason or "tmdb_no_results"
        stats.left_unmatched += 1
        stats.count_reason(reason)
        if dry_run:
            stats.would_keep += 1
            _add_sample(stats, cfg, prepared, "keep", reason=reason, title=used_title)
            return "would_keep"
        assert writer is not None
        try:
            outcome = writer.mark_unmatched(share_key, reason)
        except SupabaseError as exc:
            stats.write_failures += 1
            if exc.transient:
                stats.temporary_failures += 1
            else:
                stats.permanent_failures += 1
            _record_failure(
                writer, prepared, str(exc),
                1 if not exc.transient else cfg.failure_max_attempts,
                dry_run, stats, logger,
                use_failure_ledger=cfg.use_failure_ledger,
            )
            return "temp_failure" if exc.transient else "perm_failure"
        stats.write_successes += 1
        if outcome.status == "not_found":
            stats.not_found += 1
        elif outcome.status == "invalid_reason":
            stats.permanent_failures += 1
            _record_failure(
                writer, prepared, f"invalid reason {reason}", 1, dry_run, stats, logger,
                use_failure_ledger=cfg.use_failure_ledger,
            )
            return "perm_failure"
        return "marked_unmatched"

    match = result.match
    validation = validate_match(match)
    if not validation.ok:
        stats.permanent_failures += 1
        _record_failure(
            writer, prepared, "invalid match: " + ",".join(validation.errors), 1, dry_run, stats, logger,
            use_failure_ledger=cfg.use_failure_ledger,
        )
        return "perm_failure"

    media_type = str(match.get("media_type"))
    if dry_run:
        stats.would_move += 1
        if media_type == "movie":
            stats.movies_matched += 1
        else:
            stats.tv_matched += 1
        _add_sample(stats, cfg, prepared, "move", match=match, title=used_title)
        return "would_move"

    assert writer is not None
    try:
        outcome = writer.move_share(row, match, used_title, prepared.uploader)
    except SupabaseError as exc:
        stats.write_failures += 1
        if exc.transient:
            stats.temporary_failures += 1
        else:
            stats.permanent_failures += 1
        _record_failure(
            writer, prepared, str(exc),
            cfg.failure_max_attempts if exc.transient else 1,
            dry_run, stats, logger,
            use_failure_ledger=cfg.use_failure_ledger,
        )
        logger.warning(
            "move_failed",
            extra={"event": "move_failed", "share_key": share_key, "status": exc.status, "transient": exc.transient},
        )
        return "temp_failure" if exc.transient else "perm_failure"

    stats.write_successes += 1
    if outcome.status == "already_moved":
        stats.already_moved += 1
    elif outcome.status == "not_found":
        stats.not_found += 1
        return "not_found"

    if media_type == "movie":
        stats.movies_matched += 1
    else:
        stats.tv_matched += 1
    return "moved"


def _add_sample(
    stats: RunStats,
    cfg: Config,
    prepared: PreparedRow,
    action: str,
    *,
    match: Optional[Mapping[str, Any]] = None,
    reason: Optional[str] = None,
    title: Optional[str] = None,
) -> None:
    if len(stats.dry_run_sample) >= cfg.dry_run_sample:
        return
    item: Dict[str, Any] = {
        "share_key": str(prepared.row.get("share_key") or ""),
        "cleaned_title": title or prepared.title,
        "action": action,
    }
    if match:
        item.update(
            {
                "tmdb_id": match.get("tmdb_id"),
                "media_type": match.get("media_type"),
                "matched_title": match.get("title"),
                "year": match.get("year"),
                "confidence": match.get("confidence_score"),
            }
        )
    if reason:
        item["reason"] = reason
    stats.dry_run_sample.append(item)


def _read_input_rows(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            rows.append(json.loads(line))
    return rows


def _load_pending_work(
    writer: DatabaseWriter,
    cursor: int,
    reasons: Sequence[str],
    limit: int,
    *,
    use_failure_ledger: bool = True,
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], Optional[SupabaseError]]:
    """Read the failure ledger and next eligible batch without writing.

    A failure-ledger read error is returned to the caller instead of being
    silently treated as an empty ledger. The batch read is allowed to raise:
    an RPC error must fail the run, never look like an empty queue.

    All-scope executions set use_failure_ledger=False: they scan
    unmatched_shares directly and never touch the shared failure ledger.
    """
    failures: List[Dict[str, Any]] = []
    ledger_error: Optional[SupabaseError] = None
    if use_failure_ledger:
        try:
            failures = writer.list_failures(limit)
        except SupabaseError as exc:
            failures = []
            ledger_error = exc
    batch = writer.fetch_batch(cursor, limit, reasons)
    return failures, batch, ledger_error


def _idle_stats(cfg: Config, cursor: int, cache: TmdbCache) -> RunStats:
    stats = RunStats(mode=cfg.mode)
    stats.checkpoint_position = cursor
    stats.cache = cache.stats()
    stats.finish()
    if cfg.all_scope:
        stats.next_execution_recommendation = (
            "No unmatched records in the wildcard view; no database changes were made. "
            "A new scope=all execution will start a fresh full scan."
        )
    else:
        stats.next_execution_recommendation = (
            "No eligible records after the checkpoint and no retryable failures; "
            "no database changes were made. The next scheduled run will check again."
        )
    return stats


def run_worker(
    cfg: Config,
    *,
    tmdb: TMDBClient,
    writer: Optional[DatabaseWriter],
    checkpoint: Optional[CheckpointStore],
    state: WorkerState,
    input_rows: Optional[Sequence[Mapping[str, Any]]] = None,
    logger: Optional[logging.Logger] = None,
    stop_flag: Optional[Dict[str, bool]] = None,
) -> RunStats:
    logger = logger or logging.getLogger("worker")
    stop_flag = stop_flag if stop_flag is not None else {"stop": False}
    stats = RunStats(mode=cfg.mode)
    cursor = state.cursor_id

    logger.info(
        "run_started",
        extra={
            "event": "run_started",
            "run_id": stats.run_id,
            "mode": cfg.mode,
            "worker": cfg.worker_name,
            "cursor": cursor,
            "reasons": list(cfg.reasons),
            "batch_size": cfg.batch_size,
            "max_batches": cfg.max_batches,
            "max_records": cfg.max_records,
            "cache_seed": str(cfg.cache_seed_path) if cfg.cache_seed_path else None,
        },
    )

    if stop_flag["stop"]:
        if not cfg.dry_run and checkpoint is not None:
            checkpoint.save(cursor, "interrupted", stats.to_dict(), stats.run_id)
        stats.checkpoint_position = cursor
        stats.cache = tmdb.cache.stats()
        stats.finish()
        stats.next_execution_recommendation = _interrupted_recommendation(cfg, before_processing=True)
        logger.info("run_summary", extra={"event": "run_summary", **stats.to_dict()})
        return stats

    failures: List[Dict[str, Any]] = []
    first_batch: List[Dict[str, Any]] = []
    ledger_error: Optional[SupabaseError] = None
    if not cfg.dry_run and writer is not None:
        # Read-only preflight. Do not persist a "running" state until we know
        # there is a batch or a retryable failure to work on, so an idle run
        # makes no database changes at all.
        failures, first_batch, ledger_error = _load_pending_work(
            writer, cursor, cfg.reasons, cfg.batch_size,
            use_failure_ledger=cfg.use_failure_ledger,
        )
        if not failures and not first_batch:
            if ledger_error is not None:
                raise ledger_error
            logger.info("idle_no_work", extra={"event": "idle_no_work", "cursor": cursor})
            idle = _idle_stats(cfg, cursor, tmdb.cache)
            logger.info("run_summary", extra={"event": "run_summary", **idle.to_dict()})
            return idle
        if ledger_error is not None:
            logger.warning(
                "failure_ledger_read_failed",
                extra={
                    "event": "failure_ledger_read_failed",
                    "error": type(ledger_error).__name__,
                    "transient": ledger_error.transient,
                },
            )
        if checkpoint is not None:
            checkpoint.save(cursor, "running", state.stats, stats.run_id)

    # Retry the failure ledger first, bounded to one batch. All-scope runs
    # never touch the shared ledger; they scan current unmatched rows directly.
    if not cfg.dry_run and cfg.use_failure_ledger and writer is not None:
        for failure in failures:
            if stop_flag["stop"] or stats.records_processed >= cfg.max_records:
                break
            payload = failure.get("payload")
            if not isinstance(payload, dict) or not payload:
                share_key = str(failure.get("share_key") or "")
                payload = {"share_key": share_key}
            prepared = prepare_row(payload)
            stats.records_processed += 1
            stats.failure_retries += 1
            outcome = process_row(
                prepared, cfg=cfg, tmdb=tmdb, writer=writer, stats=stats,
                dry_run=False, logger=logger,
            )
            if outcome in {"moved", "already_moved", "not_found", "marked_unmatched", "invalid"}:
                share_key = str(payload.get("share_key") or "")
                if share_key:
                    try:
                        writer.clear_failure(share_key)
                    except SupabaseError as exc:
                        logger.warning(
                            "failure_ledger_clear_failed",
                            extra={"event": "failure_ledger_clear_failed", "share_key": share_key, "error": type(exc).__name__},
                        )

    pending_batch: Optional[List[Dict[str, Any]]] = first_batch if first_batch else None

    offset = 0
    batch_index = 0

    while batch_index < cfg.max_batches and stats.records_processed < cfg.max_records:
        if stop_flag["stop"]:
            break

        if input_rows is not None:
            batch = list(input_rows[offset: offset + cfg.batch_size])
            offset += len(batch)
        elif pending_batch is not None:
            batch = pending_batch
            pending_batch = None
        else:
            if writer is None:
                raise RuntimeError("writer is required when no input file is provided")
            batch = writer.fetch_batch(cursor, cfg.batch_size, cfg.reasons)

        if not batch:
            break

        stats.records_discovered += len(batch)
        unique_rows, skipped_duplicates = deduplicate_rows(batch)
        stats.duplicates_detected += skipped_duplicates
        batch_max_id = max((_row_id(row) for row in batch), default=0)

        prepared_rows = [prepare_row(row) for row in unique_rows]

        # One cache prefetch per batch: only search keys that may be needed.
        search_keys: List[str] = []
        for prepared in prepared_rows:
            if prepared.title:
                search_keys.extend(tmdb.search_keys(prepared.title, prepared.year_hint))
        if search_keys:
            tmdb.cache.prefetch(search_keys)

        batch_start_processed = stats.records_processed
        last_id = cursor
        completed_batch = True
        for prepared in prepared_rows:
            if stop_flag["stop"] or stats.records_processed >= cfg.max_records:
                completed_batch = False
                break
            last_id = max(last_id, _row_id(prepared.row))
            stats.records_processed += 1
            process_row(
                prepared, cfg=cfg, tmdb=tmdb, writer=writer, stats=stats,
                dry_run=cfg.dry_run, logger=logger,
            )

        if completed_batch:
            # Duplicates and other skipped rows are terminal, so the cursor can
            # safely move past the whole batch.
            last_id = max(last_id, batch_max_id)

        cursor = max(cursor, last_id)
        stats.checkpoint_position = cursor
        stats.batches += 1

        if not cfg.dry_run:
            if writer is not None:
                tmdb.cache.flush()
            if checkpoint is not None:
                checkpoint.save(cursor, "running", stats.to_dict(), stats.run_id)

        logger.info(
            "batch_complete",
            extra={
                "event": "batch_complete",
                "batch": stats.batches,
                "batch_rows": len(batch),
                "processed_this_batch": stats.records_processed - batch_start_processed,
                "cursor": cursor,
                "moved": stats.movies_matched + stats.tv_matched,
                "left_unmatched": stats.left_unmatched,
                "temp_failures": stats.temporary_failures,
                "perm_failures": stats.permanent_failures,
            },
        )

        batch_index += 1
        if len(batch) < cfg.batch_size:
            break

    stats.checkpoint_position = cursor
    stats.cache = tmdb.cache.stats()

    remaining: Optional[int] = None
    if writer is not None and input_rows is None:
        try:
            counts = writer.counts(cfg.reasons)
            eligible = counts.get("eligible")
            remaining = int(eligible) if eligible is not None else None
        except (SupabaseError, TypeError, ValueError):
            remaining = None

    stats.finish()
    stats.next_execution_recommendation = _recommendation(cfg, stats, remaining, stop_flag["stop"])

    if not cfg.dry_run and checkpoint is not None:
        final_status = "interrupted" if stop_flag["stop"] else ("completed" if remaining == 0 else "idle")
        checkpoint.save(cursor, final_status, stats.to_dict(), stats.run_id)

    logger.info("run_summary", extra={"event": "run_summary", **stats.to_dict()})
    return stats


def _interrupted_recommendation(cfg: Config, *, before_processing: bool = False) -> str:
    """Interruption messaging that never promises an all-scope resume."""
    if cfg.all_scope:
        if before_processing:
            return (
                "Interrupted before processing; scope=all checkpoints are not resumable "
                "across dispatches, so a new execution starts a fresh full scan from id=0."
            )
        return (
            "Interrupted: scope=all checkpoints are not resumable across dispatches; "
            "a new execution starts a fresh full scan from id=0."
        )
    if before_processing:
        return "Interrupted before processing; the next run resumes from the saved checkpoint."
    return "Interrupted: this execution resumes from its own saved checkpoint."


def _recommendation(cfg: Config, stats: RunStats, remaining: Optional[int], stopped: bool) -> str:
    if cfg.dry_run:
        if cfg.all_scope:
            return "Dry run only: review the sample, then dispatch a real run with confirm_all_run=true."
        return "Dry run only: review the sample, then approve the first real run."
    if stopped:
        return _interrupted_recommendation(cfg)
    if cfg.all_scope:
        if remaining == 0:
            return "All currently present unmatched records were scanned; no rows remain in the wildcard view."
        suffix = f"{remaining} unmatched records remain in the wildcard view. " if remaining is not None else ""
        return (
            suffix
            + "Each new scope=all execution is a fresh full scan; dispatch another one to continue."
        )
    if remaining == 0:
        return "No eligible records remain; scheduled runs will pick up new records."
    if remaining is not None:
        return f"{remaining} eligible records remain; the next scheduled run continues automatically."
    return "Run again to continue from the saved checkpoint."


def _summary_cell(value: Any) -> str:
    return str(value if value is not None else "").replace("|", "\\|").replace("\n", " ")


def _write_step_summary(stats: RunStats, cfg: Config) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        f"## Khemirix worker run `{stats.run_id}`",
        "",
        f"Mode: **{cfg.mode}** · Scope: **{cfg.scope}** · Worker: `{cfg.worker_name}`",
        "",
    ]
    if cfg.all_scope:
        lines.extend(
            [
                "> All-scope execution: this checkpoint namespace is unique to this run "
                "(run id + attempt). Every new execution starts a fresh full scan from "
                "id=0. The shared normal-worker failure ledger is not used.",
                "",
            ]
        )
    lines.extend(
        [
            "| Metric | Value |",
            "|---|---|",
            f"| Mode | {_summary_cell(cfg.mode)} |",
            f"| Scope | {_summary_cell(cfg.scope)} |",
            f"| Execution worker | `{_summary_cell(cfg.worker_name)}` |",
            f"| Reason filter | {_summary_cell(', '.join(cfg.reasons))} |",
            f"| Records discovered | {stats.records_discovered} |",
            f"| Records processed | {stats.records_processed} |",
            f"| Movies matched | {stats.movies_matched} |",
            f"| TV matched | {stats.tv_matched} |",
            f"| Left unmatched | {stats.left_unmatched} |",
            f"| Duplicates detected | {stats.duplicates_detected} |",
            f"| Invalid records | {stats.invalid_records} |",
            f"| Temporary failures | {stats.temporary_failures} |",
            f"| Permanent failures | {stats.permanent_failures} |",
            f"| Write successes | {stats.write_successes} |",
            f"| Write failures | {stats.write_failures} |",
            f"| Checkpoint position | {stats.checkpoint_position} |",
            f"| Next recommendation | {_summary_cell(stats.next_execution_recommendation)} |",
        ]
    )
    if stats.errors_sample:
        lines.extend(["", "### Error sample", "", "| Share key | Error |", "|---|---|"])
        for item in stats.errors_sample[:20]:
            lines.append(
                f"| `{_summary_cell(item.get('share_key'))}` | "
                f"{_summary_cell(redact_text(item.get('error')))} |"
            )
    if cfg.dry_run and stats.dry_run_sample:
        lines.extend(["", "### Dry-run sample", "", "| Share key | Title | Action | TMDB |", "|---|---|---|---|"])
        for item in stats.dry_run_sample:
            tmdb = item.get("tmdb_id")
            lines.append(
                f"| `{_summary_cell(item.get('share_key'))}` | {_summary_cell(item.get('cleaned_title'))} | "
                f"{_summary_cell(item.get('action'))} | "
                f"{_summary_cell(tmdb if tmdb else item.get('reason', ''))} |"
            )
    try:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    except OSError:
        pass


def main() -> int:
    cfg = Config.from_env()
    logger = configure_logging(cfg.log_level)

    try:
        cfg.validate()
    except ValueError as exc:
        logger.error("config_invalid", extra={"event": "config_invalid", "error": str(exc)})
        return 2

    logger.info("config_loaded", extra={"event": "config_loaded", **cfg.public_dict()})

    if cfg.input_file is not None and not cfg.dry_run:
        logger.error(
            "input_file_requires_dry_run",
            extra={"event": "input_file_requires_dry_run"},
        )
        return 2

    http = HttpClient(
        timeout=cfg.request_timeout,
        max_retries=cfg.max_retries,
        backoff_base=cfg.backoff_base,
        backoff_max=cfg.backoff_max,
        jitter=cfg.request_jitter,
        logger=logger,
    )

    writer: Optional[DatabaseWriter] = None
    checkpoint: Optional[CheckpointStore] = None
    state = WorkerState(worker_name=cfg.worker_name)

    if cfg.input_file is None or cfg.mode in {"status", "pause", "resume"}:
        supabase = SupabaseClient(cfg.supabase_url, cfg.supabase_key, http, logger=logger)
        writer = DatabaseWriter(supabase, logger=logger)
        checkpoint = CheckpointStore(writer, cfg.worker_name)
        try:
            state = state_for_execution(cfg.scope, cfg.worker_name, checkpoint.load())
        except SupabaseError as exc:
            logger.error(
                "checkpoint_unavailable",
                extra={"event": "checkpoint_unavailable", "status": exc.status, "error": exc.message},
            )
            logger.error(
                "checkpoint_hint",
                extra={"event": "checkpoint_hint", "hint": "Apply migrations/001_worker_infrastructure.sql first."},
            )
            return 2

    cache_remote = writer if (cfg.use_supabase_cache and writer is not None) else None
    cache = TmdbCache(seed_path=cfg.cache_seed_path, remote=cache_remote, logger=logger)
    tmdb = TMDBClient(
        api_key=cfg.tmdb_api_key,
        http=http,
        cache=cache,
        min_interval=cfg.tmdb_min_interval,
        logger=logger,
    )

    if cfg.mode == "status":
        counts: Dict[str, Any] = {}
        if writer is not None:
            try:
                counts = writer.counts(cfg.reasons)
            except SupabaseError as exc:
                logger.warning("counts_failed", extra={"event": "counts_failed", "error": exc.message})
        logger.info(
            "status_report",
            extra={
                "event": "status_report",
                "worker": state.worker_name,
                "cursor_id": state.cursor_id,
                "status": state.status,
                "last_run_id": state.last_run_id,
                "counts": counts,
            },
        )
        return 0

    if cfg.mode == "pause":
        if checkpoint is not None:
            checkpoint.save(state.cursor_id, "paused", state.stats, state.last_run_id)
        logger.info("paused", extra={"event": "paused", "cursor": state.cursor_id})
        return 0

    if cfg.mode == "resume":
        if checkpoint is not None:
            checkpoint.save(state.cursor_id, "idle", state.stats, state.last_run_id)
        state = WorkerState(
            worker_name=state.worker_name,
            cursor_id=state.cursor_id,
            status="idle",
            stats=state.stats,
            last_run_id=state.last_run_id,
        )

    if cfg.mode == "run" and state.status == "paused":
        logger.info(
            "worker_paused",
            extra={"event": "worker_paused", "hint": "Dispatch mode=resume to continue."},
        )
        return 0

    # Read-only idle gate. If there is no eligible row after the checkpoint
    # and no retryable failure, exit successfully without touching any table.
    # This also avoids requiring TMDB availability when there is no work.
    if cfg.mode == "run" and cfg.input_file is None and writer is not None:
        try:
            pending_failures, pending_batch, ledger_error = _load_pending_work(
                writer, state.cursor_id, cfg.reasons, 1,
                use_failure_ledger=cfg.use_failure_ledger,
            )
        except SupabaseError as exc:
            logger.error(
                "preflight_failed",
                extra={
                    "event": "preflight_failed",
                    "status": exc.status,
                    "error": exc.message,
                    "transient": exc.transient,
                },
            )
            return 2

        if not pending_failures and not pending_batch:
            if ledger_error is not None:
                logger.error(
                    "preflight_failure_ledger_unavailable",
                    extra={
                        "event": "preflight_failure_ledger_unavailable",
                        "status": ledger_error.status,
                        "error": ledger_error.message,
                        "transient": ledger_error.transient,
                    },
                )
                return 2
            logger.info(
                "idle_no_work",
                extra={"event": "idle_no_work", "cursor": state.cursor_id},
            )
            idle = _idle_stats(cfg, state.cursor_id, cache)
            logger.info("run_summary", extra={"event": "run_summary", **idle.to_dict()})
            _write_step_summary(idle, cfg)
            return 0

    # TMDB auth/configuration check (cached when the seed contains it).
    try:
        configuration = tmdb.get("/configuration", {})
        if not isinstance(configuration, dict) or not configuration.get("images"):
            logger.error("tmdb_auth_failed", extra={"event": "tmdb_auth_failed"})
            return 2
    except TMDBError as exc:
        logger.error("tmdb_auth_failed", extra={"event": "tmdb_auth_failed", "status": exc.status})
        return 2

    input_rows: Optional[List[Dict[str, Any]]] = None
    if cfg.input_file is not None:
        try:
            input_rows = _read_input_rows(cfg.input_file)
        except (OSError, ValueError) as exc:
            logger.error("input_file_invalid", extra={"event": "input_file_invalid", "error": str(exc)})
            return 2
        logger.info("input_file_loaded", extra={"event": "input_file_loaded", "rows": len(input_rows)})

    stop_flag = {"stop": False}

    def _handle_signal(signum: int, _frame: Any) -> None:
        stop_flag["stop"] = True
        logger.warning("shutdown_requested", extra={"event": "shutdown_requested", "signal": signum})

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass

    try:
        stats = run_worker(
            cfg,
            tmdb=tmdb,
            writer=writer,
            checkpoint=checkpoint,
            state=state,
            input_rows=input_rows,
            logger=logger,
            stop_flag=stop_flag,
        )
    except Exception as exc:  # fatal: leave the checkpoint untouched
        logger.exception("worker_fatal", extra={"event": "worker_fatal", "error": type(exc).__name__})
        if checkpoint is not None and not cfg.dry_run:
            try:
                checkpoint.save(state.cursor_id, "error", state.stats, state.last_run_id)
            except Exception:
                pass
        return 1

    _write_step_summary(stats, cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
