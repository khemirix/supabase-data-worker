from conftest import FakeWriter

from worker.checkpoint import CheckpointStore, RunStats, WorkerState, new_run_id


def test_worker_state_defaults_when_missing():
    state = WorkerState.from_dict("w", None)
    assert state.worker_name == "w"
    assert state.cursor_id == 0
    assert state.status == "idle"


def test_worker_state_parses_values():
    state = WorkerState.from_dict(
        "w",
        {"worker_name": "w", "cursor_id": "42", "status": "paused", "stats": {"x": 1}},
    )
    assert state.cursor_id == 42
    assert state.status == "paused"
    assert state.stats == {"x": 1}


def test_checkpoint_load_and_save():
    writer = FakeWriter()
    writer.state["cursor_id"] = 10
    store = CheckpointStore(writer, "w")
    loaded = store.load()
    assert loaded.cursor_id == 10

    saved = store.save(20, "running", {"a": 1}, "run_1")
    assert saved.cursor_id == 20
    assert saved.status == "running"
    assert writer.state["last_run_id"] == "run_1"


def test_checkpoint_cursor_is_monotonic():
    writer = FakeWriter()
    writer.state["cursor_id"] = 100
    store = CheckpointStore(writer, "w")
    saved = store.save(50, "running", {}, "run_1")
    assert saved.cursor_id == 100


def test_run_stats_report_fields():
    stats = RunStats()
    stats.records_discovered = 5
    stats.records_processed = 4
    stats.movies_matched = 2
    stats.tv_matched = 1
    stats.left_unmatched = 1
    stats.finish()
    data = stats.to_dict()
    for key in (
        "run_id", "started_at", "completed_at", "records_discovered", "records_processed",
        "movies_matched", "tv_matched", "left_unmatched", "duplicates_detected",
        "invalid_records", "temporary_failures", "permanent_failures",
        "write_successes", "write_failures", "checkpoint_position",
        "next_execution_recommendation",
    ):
        assert key in data
    assert data["completed_at"] is not None


def test_run_id_is_unique_and_prefixed():
    first = new_run_id()
    second = new_run_id()
    assert first.startswith("run_")
    assert first != second
