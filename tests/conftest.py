"""Shared fixtures and fakes. No network access is used anywhere."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from worker.cache import TmdbCache  # noqa: E402
from worker.config import Config  # noqa: E402
from worker.database_writer import MarkOutcome, MoveOutcome  # noqa: E402
from worker.supabase_client import SupabaseError  # noqa: E402


def make_row(**overrides: Any) -> Dict[str, Any]:
    row = {
        "id": 1,
        "share_key": "abc123",
        "share_url": "https://www.febbox.com/share/abc123",
        "source_name": "Some Movie Shared by Tester",
        "cleaned_title": "Some Movie",
        "uploader": "Tester",
        "reason": "tmdb_not_identified_no_api_key",
    }
    row.update(overrides)
    return row


def make_match(**overrides: Any) -> Dict[str, Any]:
    match = {
        "tmdb_id": 603,
        "media_type": "movie",
        "title": "The Matrix",
        "original_title": "The Matrix",
        "release_date": "1999-03-31",
        "year": 1999,
        "poster_path": "/poster.jpg",
        "overview": "A hacker discovers the truth.",
        "normalized_title": "the matrix",
        "confidence_score": 125.0,
    }
    match.update(overrides)
    return match


def make_config(**overrides: Any) -> Config:
    values = {
        "supabase_url": "https://example.supabase.co",
        "supabase_key": "sb_secret_test_value",
        "tmdb_api_key": "test-tmdb-key",
        "batch_size": 10,
        "max_batches": 10,
        "max_records": 100,
        "cache_seed_path": None,
        "use_supabase_cache": False,
        "request_jitter": False,
    }
    values.update(overrides)
    return Config(**values)


class FakeTMDB:
    """Duck-typed replacement for TMDBClient used by pick_best_match."""

    def __init__(
        self,
        movie_results: Any = None,
        tv_results: Any = None,
        movie_details: Any = None,
        tv_details: Any = None,
    ) -> None:
        self.movie_results = movie_results if movie_results is not None else []
        self.tv_results = tv_results if tv_results is not None else []
        self.movie_details_map = movie_details if movie_details is not None else {}
        self.tv_details_map = tv_details if tv_details is not None else {}
        self.cache = TmdbCache(seed_path=None, remote=None)
        self.searches: List[tuple] = []

    @staticmethod
    def _resolve(value: Any, *args: Any) -> Any:
        return value(*args) if callable(value) else value

    def search_keys(self, query: str, year: Optional[int]) -> List[str]:
        return []

    def search_movie(self, query: str, year: Optional[int] = None) -> List[Dict[str, Any]]:
        self.searches.append(("movie", query, year))
        return self._resolve(self.movie_results, query, year)

    def search_tv(self, query: str, year: Optional[int] = None) -> List[Dict[str, Any]]:
        self.searches.append(("tv", query, year))
        return self._resolve(self.tv_results, query, year)

    def movie_details(self, movie_id: int) -> Dict[str, Any]:
        return self.movie_details_map.get(movie_id, {})

    def tv_details(self, tv_id: int) -> Dict[str, Any]:
        return self.tv_details_map.get(tv_id, {})


class FakeWriter:
    """In-memory DatabaseWriter replacement."""

    def __init__(
        self,
        batches: Optional[List[List[Dict[str, Any]]]] = None,
        move_impl: Any = None,
        mark_impl: Any = None,
        failures: Optional[List[Dict[str, Any]]] = None,
        counts_value: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._batches = list(batches or [])
        self.move_impl = move_impl
        self.mark_impl = mark_impl
        self.failures = list(failures or [])
        self.counts_value = counts_value or {"eligible": 0}
        self.calls: List[tuple] = []
        self.failures_recorded: List[Dict[str, Any]] = []
        self.failures_cleared: List[str] = []
        self.states: List[Dict[str, Any]] = []
        self.set_state_calls: List[tuple] = []
        self.state = {
            "worker_name": "unmatched_enrichment",
            "cursor_id": 0,
            "status": "idle",
            "stats": {},
            "last_run_id": None,
            "updated_at": None,
        }
        self.cache_entries: Dict[str, Any] = {}

    # reads
    def fetch_batch(self, after_id: int, limit: int, reasons: Any) -> List[Dict[str, Any]]:
        self.calls.append(("fetch_batch", after_id, limit, tuple(reasons)))
        return self._batches.pop(0) if self._batches else []

    def fetch_by_keys(self, keys: Any) -> List[Dict[str, Any]]:
        return []

    def counts(self, reasons: Any) -> Dict[str, Any]:
        self.calls.append(("counts", tuple(reasons)))
        return dict(self.counts_value)

    # existing RPC
    def move_share(self, row: Any, match: Any, cleaned_title: Any, uploader: Any) -> MoveOutcome:
        self.calls.append(("move_share", row.get("share_key")))
        if self.move_impl is not None:
            return self.move_impl(row, match)
        return MoveOutcome("moved", movie_id=1, share_id=1)

    def mark_unmatched(self, share_key: str, reason: str) -> MarkOutcome:
        self.calls.append(("mark_unmatched", share_key, reason))
        if self.mark_impl is not None:
            return self.mark_impl(share_key, reason)
        return MarkOutcome("updated", 1)

    # checkpoint
    def get_state(self, worker_name: str) -> Dict[str, Any]:
        return dict(self.state)

    def set_state(self, worker_name: str, cursor_id: int, status: str, stats: Any, run_id: Any) -> Dict[str, Any]:
        self.calls.append(("set_state", cursor_id, status))
        self.set_state_calls.append((worker_name, cursor_id, status))
        self.state = {
            "worker_name": worker_name,
            "cursor_id": max(int(self.state.get("cursor_id") or 0), int(cursor_id)),
            "status": status,
            "stats": dict(stats),
            "last_run_id": run_id,
            "updated_at": "now",
        }
        self.states.append(dict(self.state))
        return dict(self.state)

    # failure ledger
    def record_failure(self, share_key: str, payload: Any, error: str, max_attempts: int) -> Dict[str, Any]:
        self.calls.append(("record_failure", share_key, max_attempts))
        self.failures_recorded.append({"share_key": share_key, "error": error, "max_attempts": max_attempts})
        return {"status": "recorded", "attempts": 1, "permanent": max_attempts <= 1}

    def clear_failure(self, share_key: str) -> None:
        self.calls.append(("clear_failure", share_key))
        self.failures_cleared.append(share_key)

    def list_failures(self, limit: int) -> List[Dict[str, Any]]:
        self.calls.append(("list_failures", limit))
        return list(self.failures)

    # cache
    def cache_get(self, keys: Any) -> Dict[str, Any]:
        return {key: self.cache_entries[key] for key in keys if key in self.cache_entries}

    def cache_put(self, entries: Any) -> None:
        for entry in entries:
            self.cache_entries[entry["key"]] = entry["payload"]


@pytest.fixture
def row() -> Dict[str, Any]:
    return make_row()


@pytest.fixture
def match() -> Dict[str, Any]:
    return make_match()


@pytest.fixture
def config() -> Config:
    return make_config()


def transient_error(message: str = "connection reset") -> SupabaseError:
    return SupabaseError(503, "PGRST000", message, transient=True)


def permanent_error(message: str = "permission denied") -> SupabaseError:
    return SupabaseError(403, "42501", message, transient=False)
