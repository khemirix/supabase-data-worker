import pytest

from conftest import FakeTMDB, FakeWriter, make_config, make_row, transient_error

from worker.checkpoint import CheckpointStore, WorkerState
from worker.main import _load_pending_work, run_worker
from worker.supabase_client import SupabaseError


def movie(tmdb_id, title, year):
    return {
        "id": tmdb_id,
        "title": title,
        "original_title": title,
        "release_date": f"{year}-01-01",
        "popularity": 10.0,
    }


def details(tmdb_id, title, year):
    return {
        "id": tmdb_id,
        "title": title,
        "original_title": title,
        "release_date": f"{year}-01-01",
        "poster_path": "/p.jpg",
        "overview": "overview",
    }


def matched_tmdb():
    def results(query, year):
        if query == "The Matrix":
            return [movie(603, "The Matrix", 1999)]
        return []

    return FakeTMDB(movie_results=results, movie_details={603: details(603, "The Matrix", 1999)})


def test_dry_run_makes_no_writes():
    rows = [
        make_row(id=1, share_key="a1", share_url="https://www.febbox.com/share/a1", cleaned_title="The Matrix"),
        make_row(id=2, share_key="b2", share_url="https://www.febbox.com/share/b2", cleaned_title="Nonexistent Film"),
    ]
    writer = FakeWriter(batches=[rows])
    config = make_config(mode="dry_run", batch_size=10, max_batches=1)
    state = WorkerState(worker_name="w", cursor_id=0)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=None, state=state,
    )

    assert stats.would_move == 1
    assert stats.would_keep == 1
    assert stats.movies_matched == 1
    assert stats.left_unmatched == 1
    assert not any(call[0] in {"move_share", "mark_unmatched", "set_state"} for call in writer.calls)
    assert len(stats.dry_run_sample) == 2


def test_partial_batch_failure_does_not_abort():
    rows = [
        make_row(id=1, share_key="a1", share_url="https://www.febbox.com/share/a1", cleaned_title="The Matrix"),
        make_row(id=2, share_key="b2", share_url="https://www.febbox.com/share/b2", cleaned_title="The Matrix"),
        make_row(id=3, share_key="c3", share_url="https://www.febbox.com/share/c3", cleaned_title="The Matrix"),
    ]

    def move_impl(row, match):
        if row["share_key"] == "b2":
            raise transient_error("connection reset")
        from worker.database_writer import MoveOutcome
        return MoveOutcome("moved", 1, 1)

    writer = FakeWriter(batches=[rows], move_impl=move_impl)
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=WorkerState(worker_name="w", cursor_id=0),
    )

    assert stats.records_processed == 3
    assert stats.write_successes == 2
    assert stats.temporary_failures == 1
    assert stats.checkpoint_position == 3
    assert writer.failures_recorded[0]["share_key"] == "b2"
    assert writer.state["cursor_id"] == 3


def test_max_records_stops_mid_batch_and_keeps_cursor_exact():
    rows = [
        make_row(id=10 + index, share_key=f"k{index}", share_url=f"https://www.febbox.com/share/k{index}", cleaned_title="The Matrix")
        for index in range(5)
    ]
    writer = FakeWriter(batches=[rows])
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=5, max_batches=1, max_records=2)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=WorkerState(worker_name="w", cursor_id=0),
    )

    assert stats.records_processed == 2
    assert stats.checkpoint_position == 11
    assert writer.state["cursor_id"] == 11


def test_failure_ledger_retry_and_clear():
    row = make_row(id=5, share_key="a1", share_url="https://www.febbox.com/share/a1", cleaned_title="The Matrix")
    writer = FakeWriter(
        batches=[[]],
        failures=[{"share_key": "a1", "payload": row, "attempts": 1}],
    )
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=WorkerState(worker_name="w", cursor_id=0),
    )

    assert stats.failure_retries == 1
    assert writer.failures_cleared == ["a1"]
    assert stats.write_successes == 1


def test_duplicates_are_detected_and_skipped():
    rows = [
        make_row(id=1, share_key="dup", share_url="https://www.febbox.com/share/dup", cleaned_title="The Matrix"),
        make_row(id=2, share_key="dup", share_url="https://www.febbox.com/share/dup", cleaned_title="The Matrix"),
    ]
    writer = FakeWriter(batches=[rows])
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=WorkerState(worker_name="w", cursor_id=0),
    )

    assert stats.duplicates_detected == 1
    assert stats.records_processed == 1
    assert stats.write_successes == 1
    assert stats.checkpoint_position == 2


def test_stop_flag_marks_interrupted_without_processing():
    writer = FakeWriter(batches=[[make_row()]])
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=WorkerState(worker_name="w", cursor_id=7),
        stop_flag={"stop": True},
    )

    assert stats.records_processed == 0
    assert stats.checkpoint_position == 7
    assert writer.state["status"] == "interrupted"


def test_unidentifiable_record_is_marked_unmatched():
    row = make_row(id=1, share_key="a1", share_url="https://www.febbox.com/share/a1", cleaned_title="????????")
    writer = FakeWriter(batches=[[row]])
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=WorkerState(worker_name="w", cursor_id=0),
    )

    assert stats.left_unmatched == 1
    assert stats.reason_counts["unidentifiable_name"] == 1
    assert writer.calls[-3][0] == "mark_unmatched" or any(c[0] == "mark_unmatched" for c in writer.calls)


def test_stored_title_falls_back_to_fresh_clean():
    row = make_row(
        id=1,
        share_key="a1",
        share_url="https://www.febbox.com/share/a1",
        source_name="One.For.The.Road.2019.1080p.WEB-DL.x264",
        cleaned_title="One For The Road 201",
        uploader="ShowBox",
    )

    def results(query, year):
        if query.lower() == "one for the road" and year == 2019:
            return [movie(9001, "One for the Road", 2019)]
        return []

    tmdb = FakeTMDB(
        movie_results=results,
        movie_details={9001: details(9001, "One for the Road", 2019)},
    )
    writer = FakeWriter(batches=[[row]])
    config = make_config(mode="dry_run", batch_size=10, max_batches=1)

    stats = run_worker(
        config, tmdb=tmdb, writer=writer, checkpoint=None,
        state=WorkerState(worker_name="w", cursor_id=0),
    )

    assert stats.would_move == 1
    assert stats.movies_matched == 1
    assert stats.left_unmatched == 0
    assert stats.dry_run_sample[0]["cleaned_title"] == "One For The Road"
    assert stats.dry_run_sample[0]["tmdb_id"] == 9001


def test_invalid_record_is_counted_not_written():
    row = make_row(id=1, share_key="a1", share_url="https://evil.example/share/a1", cleaned_title="The Matrix")
    writer = FakeWriter(batches=[[row]])
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=WorkerState(worker_name="w", cursor_id=0),
    )

    assert stats.invalid_records == 1
    assert not any(call[0] in {"move_share", "mark_unmatched"} for call in writer.calls)


def test_idle_run_makes_no_database_changes():
    writer = FakeWriter(batches=[], failures=[])
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)
    state = WorkerState(worker_name="w", cursor_id=42)

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=state,
    )

    assert stats.records_discovered == 0
    assert stats.records_processed == 0
    assert stats.checkpoint_position == 42
    assert stats.next_execution_recommendation.startswith("No eligible records")
    assert writer.states == []
    assert writer.failures_recorded == []
    assert writer.failures_cleared == []
    assert writer.cache_entries == {}
    assert not any(
        call[0] in {"move_share", "mark_unmatched", "set_state", "record_failure", "clear_failure"}
        for call in writer.calls
    )


def test_new_record_after_idle_is_discovered():
    writer = FakeWriter(batches=[], failures=[])
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)
    state = WorkerState(worker_name="w", cursor_id=0)

    idle = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=state,
    )
    assert idle.records_processed == 0
    assert writer.states == []

    writer._batches.append([
        make_row(
            id=101,
            share_key="new101",
            share_url="https://www.febbox.com/share/new101",
            cleaned_title="The Matrix",
        )
    ])
    state_after_idle = checkpoint.load()
    assert state_after_idle.cursor_id == 0

    stats = run_worker(
        config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
        state=state_after_idle,
    )

    assert stats.records_discovered == 1
    assert stats.records_processed == 1
    assert stats.checkpoint_position == 101
    assert writer.state["cursor_id"] == 101
    assert any(call[0] == "move_share" for call in writer.calls)


def test_transient_ledger_error_is_not_an_empty_queue():
    writer = FakeWriter(batches=[], failures=[])

    def fail_ledger(limit):
        raise transient_error("ledger unavailable")

    writer.list_failures = fail_ledger
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)

    with pytest.raises(SupabaseError):
        run_worker(
            config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
            state=WorkerState(worker_name="w", cursor_id=0),
        )

    assert writer.states == []


def test_transient_batch_error_is_not_an_empty_queue():
    writer = FakeWriter(batches=[], failures=[])

    def fail_batch(after_id, limit, reasons):
        raise transient_error("batch fetch unavailable")

    writer.fetch_batch = fail_batch
    checkpoint = CheckpointStore(writer, "w")
    config = make_config(mode="run", batch_size=10, max_batches=1)

    with pytest.raises(SupabaseError):
        run_worker(
            config, tmdb=matched_tmdb(), writer=writer, checkpoint=checkpoint,
            state=WorkerState(worker_name="w", cursor_id=0),
        )

    assert writer.states == []


def test_load_pending_work_is_read_only():
    writer = FakeWriter(batches=[[make_row()]], failures=[])
    failures, batch, error = _load_pending_work(
        writer, 0, ["tmdb_not_identified_no_api_key"], 1
    )

    assert failures == []
    assert len(batch) == 1
    assert error is None
    assert not any(
        call[0] in {"move_share", "mark_unmatched", "set_state", "record_failure", "clear_failure"}
        for call in writer.calls
    )
