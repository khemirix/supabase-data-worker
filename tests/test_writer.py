from conftest import make_match, make_row, permanent_error, transient_error

import pytest

from worker.database_writer import DatabaseWriter, build_move_payload
from worker.supabase_client import SupabaseError


class FakeClient:
    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def rpc(self, name, payload=None):
        self.calls.append((name, payload))
        value = self.responses.get(name)
        if isinstance(value, Exception):
            raise value
        if callable(value):
            return value(payload)
        return value


def test_build_move_payload_has_exact_arguments():
    payload = build_move_payload(make_row(), make_match(), "The Matrix", "Tester")
    assert set(payload) == {
        "p_share_key",
        "p_tmdb_id",
        "p_media_type",
        "p_title",
        "p_original_title",
        "p_year",
        "p_release_date",
        "p_poster_path",
        "p_overview",
        "p_normalized_title",
        "p_cleaned_title",
        "p_uploader",
    }
    assert payload["p_tmdb_id"] == 603
    assert payload["p_year"] == 1999
    assert payload["p_media_type"] == "movie"


def test_build_move_payload_allows_null_year_and_date():
    match = make_match(year=None, release_date=None)
    payload = build_move_payload(make_row(), match, "Unknown", None)
    assert payload["p_year"] is None
    assert payload["p_release_date"] is None
    assert payload["p_uploader"] is None


def test_move_share_moved():
    client = FakeClient({"move_unmatched_share_to_movie": {"status": "moved", "movie_id": 7, "share_id": 9}})
    writer = DatabaseWriter(client)
    outcome = writer.move_share(make_row(), make_match(), "The Matrix", "Tester")
    assert outcome.status == "moved"
    assert outcome.movie_id == 7
    assert outcome.share_id == 9
    assert client.calls[0][0] == "move_unmatched_share_to_movie"


def test_move_share_already_moved_is_idempotent():
    client = FakeClient({"move_unmatched_share_to_movie": {"status": "already_moved", "movie_id": 7, "share_id": 9}})
    writer = DatabaseWriter(client)
    outcome = writer.move_share(make_row(), make_match(), "The Matrix", "Tester")
    assert outcome.status == "already_moved"


def test_move_share_not_found_is_terminal():
    client = FakeClient({
        "move_unmatched_share_to_movie": SupabaseError(
            400, "P0001", "unmatched share not found for key abc123", transient=False
        )
    })
    writer = DatabaseWriter(client)
    outcome = writer.move_share(make_row(), make_match(), "The Matrix", "Tester")
    assert outcome.status == "not_found"


def test_move_share_transient_error_propagates():
    client = FakeClient({"move_unmatched_share_to_movie": transient_error()})
    writer = DatabaseWriter(client)
    with pytest.raises(SupabaseError) as excinfo:
        writer.move_share(make_row(), make_match(), "The Matrix", "Tester")
    assert excinfo.value.transient is True


def test_move_share_permanent_error_propagates():
    client = FakeClient({"move_unmatched_share_to_movie": permanent_error()})
    writer = DatabaseWriter(client)
    with pytest.raises(SupabaseError) as excinfo:
        writer.move_share(make_row(), make_match(), "The Matrix", "Tester")
    assert excinfo.value.transient is False


def test_mark_unmatched_statuses():
    client = FakeClient({"worker_mark_unmatched": {"status": "updated", "id": 5}})
    writer = DatabaseWriter(client)
    outcome = writer.mark_unmatched("abc123", "ambiguous_or_low_confidence")
    assert outcome.status == "updated"
    assert client.calls[0][1] == {"p_share_key": "abc123", "p_reason": "ambiguous_or_low_confidence"}


def test_fetch_batch_passes_reasons():
    client = FakeClient({"worker_fetch_batch": [make_row()]})
    writer = DatabaseWriter(client)
    rows = writer.fetch_batch(10, 50, ["tmdb_not_identified_no_api_key"])
    assert rows[0]["share_key"] == "abc123"
    name, payload = client.calls[0]
    assert name == "worker_fetch_batch"
    assert payload["p_after_id"] == 10
    assert payload["p_limit"] == 50
    assert payload["p_reasons"] == ["tmdb_not_identified_no_api_key"]


def test_set_state_payload():
    client = FakeClient({"worker_set_state": {"cursor_id": 42, "status": "running"}})
    writer = DatabaseWriter(client)
    writer.set_state("w", 42, "running", {"a": 1}, "run_1")
    _name, payload = client.calls[0]
    assert payload["p_worker"] == "w"
    assert payload["p_cursor"] == 42
    assert payload["p_status"] == "running"
    assert payload["p_stats"] == {"a": 1}
    assert payload["p_run_id"] == "run_1"


def test_cache_put_entries():
    client = FakeClient({"tmdb_cache_put": {"status": "ok"}})
    writer = DatabaseWriter(client)
    writer.cache_put([{"key": "/search/movie?x", "payload": {"results": []}}])
    _name, payload = client.calls[0]
    assert payload["p_entries"][0]["key"] == "/search/movie?x"
