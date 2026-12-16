"""Database operations for the worker.

Every write is an idempotent RPC. The existing
public.move_unmatched_share_to_movie handles year/movie upsert, unmatched
deletion and share insertion atomically.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional

from .supabase_client import SupabaseClient, SupabaseError


@dataclass
class MoveOutcome:
    status: str  # moved | already_moved | not_found
    movie_id: Optional[int] = None
    share_id: Optional[int] = None


@dataclass
class MarkOutcome:
    status: str  # updated | not_found | invalid_reason
    record_id: Optional[int] = None


def build_move_payload(
    row: Mapping[str, Any],
    match: Mapping[str, Any],
    cleaned_title: Optional[str],
    uploader: Optional[str],
) -> Dict[str, Any]:
    """Build the exact 12-argument payload for move_unmatched_share_to_movie."""
    return {
        "p_share_key": str(row.get("share_key") or ""),
        "p_tmdb_id": int(match["tmdb_id"]),
        "p_media_type": str(match["media_type"]),
        "p_title": str(match.get("title") or ""),
        "p_original_title": match.get("original_title"),
        "p_year": match.get("year"),
        "p_release_date": match.get("release_date"),
        "p_poster_path": match.get("poster_path"),
        "p_overview": match.get("overview"),
        "p_normalized_title": match.get("normalized_title"),
        "p_cleaned_title": cleaned_title,
        "p_uploader": uploader,
    }


@dataclass
class DatabaseWriter:
    client: SupabaseClient
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("worker.db"))

    # ---- reads -----------------------------------------------------------

    def fetch_batch(self, after_id: int, limit: int, reasons: Iterable[str]) -> List[Dict[str, Any]]:
        result = self.client.rpc(
            "worker_fetch_batch",
            {"p_after_id": int(after_id), "p_limit": int(limit), "p_reasons": list(reasons)},
        )
        if result is None:
            return []
        if isinstance(result, list):
            return result
        if isinstance(result, dict):
            return [result]
        raise SupabaseError(200, None, "unexpected worker_fetch_batch response")

    def fetch_by_keys(self, keys: Iterable[str]) -> List[Dict[str, Any]]:
        result = self.client.rpc("worker_fetch_by_keys", {"p_keys": list(dict.fromkeys(keys))})
        if result is None:
            return []
        if isinstance(result, list):
            return result
        raise SupabaseError(200, None, "unexpected worker_fetch_by_keys response")

    def counts(self, reasons: Iterable[str]) -> Dict[str, Any]:
        result = self.client.rpc("worker_counts", {"p_reasons": list(reasons)})
        return result if isinstance(result, dict) else {}

    # ---- existing atomic RPC --------------------------------------------

    def move_share(
        self,
        row: Mapping[str, Any],
        match: Mapping[str, Any],
        cleaned_title: Optional[str],
        uploader: Optional[str],
    ) -> MoveOutcome:
        payload = build_move_payload(row, match, cleaned_title, uploader)
        try:
            result = self.client.rpc("move_unmatched_share_to_movie", payload)
        except SupabaseError as exc:
            message = (exc.message or "").lower()
            if "unmatched share not found" in message:
                return MoveOutcome("not_found")
            raise

        if isinstance(result, list):
            result = result[0] if result else {}
        if not isinstance(result, dict):
            raise SupabaseError(200, None, "unexpected move response")

        status = str(result.get("status") or "")
        if status not in {"moved", "already_moved"}:
            raise SupabaseError(200, None, f"unexpected move status: {status!r}")
        return MoveOutcome(
            status=status,
            movie_id=result.get("movie_id"),
            share_id=result.get("share_id"),
        )

    # ---- reason updates --------------------------------------------------

    def mark_unmatched(self, share_key: str, reason: str) -> MarkOutcome:
        result = self.client.rpc(
            "worker_mark_unmatched",
            {"p_share_key": share_key, "p_reason": reason},
        )
        if isinstance(result, list):
            result = result[0] if result else {}
        if not isinstance(result, dict):
            raise SupabaseError(200, None, "unexpected mark response")
        return MarkOutcome(str(result.get("status") or ""), result.get("id"))

    # ---- checkpoint state ------------------------------------------------

    def get_state(self, worker_name: str) -> Dict[str, Any]:
        result = self.client.rpc("worker_get_state", {"p_worker": worker_name})
        if isinstance(result, list):
            result = result[0] if result else {}
        return result if isinstance(result, dict) else {}

    def set_state(
        self,
        worker_name: str,
        cursor_id: int,
        status: str,
        stats: Mapping[str, Any],
        run_id: Optional[str],
    ) -> Dict[str, Any]:
        result = self.client.rpc(
            "worker_set_state",
            {
                "p_worker": worker_name,
                "p_cursor": int(cursor_id),
                "p_status": status,
                "p_stats": dict(stats),
                "p_run_id": run_id,
            },
        )
        return result if isinstance(result, dict) else {}

    # ---- failure ledger --------------------------------------------------

    def record_failure(
        self,
        share_key: str,
        payload: Mapping[str, Any],
        error: str,
        max_attempts: int,
    ) -> Dict[str, Any]:
        result = self.client.rpc(
            "worker_record_failure",
            {
                "p_share_key": share_key,
                "p_payload": dict(payload),
                "p_error": (error or "")[:2000],
                "p_max_attempts": int(max_attempts),
            },
        )
        return result if isinstance(result, dict) else {}

    def clear_failure(self, share_key: str) -> None:
        self.client.rpc("worker_clear_failure", {"p_share_key": share_key})

    def list_failures(self, limit: int) -> List[Dict[str, Any]]:
        result = self.client.rpc("worker_list_failures", {"p_limit": int(limit)})
        if result is None:
            return []
        if isinstance(result, list):
            return result
        raise SupabaseError(200, None, "unexpected worker_list_failures response")

    # ---- TMDB cache ------------------------------------------------------

    def cache_get(self, keys: Iterable[str]) -> Dict[str, Any]:
        result = self.client.rpc("tmdb_cache_get", {"p_keys": list(keys)})
        return result if isinstance(result, dict) else {}

    def cache_put(self, entries: List[Dict[str, Any]]) -> None:
        self.client.rpc("tmdb_cache_put", {"p_entries": entries})
