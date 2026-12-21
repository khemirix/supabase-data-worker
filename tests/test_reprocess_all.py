"""Regression tests for the permanent `scope=all` reprocessing mode.

No network access and no production data are used. The SQL assertions verify
the migration text; its runtime semantics are mirrored by reason_matches().
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from conftest import FakeTMDB, FakeWriter, make_config, make_row

from worker.cache import TmdbCache
from worker.checkpoint import CheckpointStore, RunStats, WorkerState, state_for_execution
from worker.cleaner import prepare_title
from worker.config import (
    Config,
    EXECUTION_WORKER_PREFIX,
    NORMAL_WORKER_NAME,
    WILDCARD_REASON,
    execution_worker_name,
    reason_matches,
    wildcard_reasons,
)
from worker.main import (
    _interrupted_recommendation,
    _load_pending_work,
    _recommendation,
    _write_step_summary,
    run_worker,
)
from worker.tmdb_matcher import TMDBClient, TMDBError, pick_best_match

ROOT = Path(__file__).resolve().parent.parent


def load_workflow(name: str):
    path = ROOT / ".github" / "workflows" / name
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    # PyYAML 1.1 parses the bare `on:` key as boolean True.
    return doc, doc.get("on", doc.get(True))


def base_env(**overrides):
    env = {
        "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_SECRET_KEY": "sb_secret_test",
        "TMDB_API_KEY": "tmdb-test",
    }
    env.update(overrides)
    return env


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


def matrix_row(record_id, key):
    return make_row(
        id=record_id,
        share_key=key,
        share_url=f"https://www.febbox.com/share/{key}",
        cleaned_title="The Matrix",
        reason="tmdb_not_identified_no_api_key",
    )


class FailingTMDB(FakeTMDB):
    def search_movie(self, query, year=None):
        raise TMDBError(503, "upstream unavailable")

    def search_tv(self, query, year=None):
        raise TMDBError(503, "upstream unavailable")


# 1. Default scope is "eligible". ------------------------------------------------


def test_default_scope_is_eligible():
    cfg = Config.from_env(base_env())
    assert cfg.scope == "eligible"
    assert cfg.all_scope is False
    assert cfg.use_failure_ledger is True
    assert cfg.reasons == ("tmdb_not_identified_no_api_key",)
    assert cfg.worker_name == NORMAL_WORKER_NAME
    assert cfg.public_dict()["scope"] == "eligible"


def test_invalid_scope_is_rejected():
    cfg = Config.from_env(base_env(SCOPE="bogus"))
    with pytest.raises(ValueError):
        cfg.validate()


# 2. Explicit "all" scope enables wildcard reason filtering. ---------------------


def test_explicit_all_scope_enables_wildcard_reason_filtering():
    cfg = Config.from_env(
        base_env(
            SCOPE="all",
            WORKER_REASONS="tmdb_no_results",
            GITHUB_RUN_ID="12",
            GITHUB_RUN_ATTEMPT="1",
        )
    )
    assert cfg.scope == "all"
    assert cfg.all_scope is True
    assert cfg.use_failure_ledger is False
    assert cfg.reasons == (WILDCARD_REASON,)
    assert wildcard_reasons(cfg.reasons)
    assert "tmdb_no_results" not in cfg.reasons
    assert cfg.public_dict()["scope"] == "all"


# 3. Wildcard SQL filtering includes NULL reasons. -------------------------------


def test_wildcard_filter_includes_null_reasons():
    assert reason_matches(None, (WILDCARD_REASON,)) is True
    assert reason_matches("anything", (WILDCARD_REASON,)) is True
    assert reason_matches(None, ("tmdb_no_results",)) is False
    assert reason_matches("tmdb_no_results", ("tmdb_no_results",)) is True
    assert reason_matches("other", ("tmdb_no_results",)) is False


def test_migration_002_extends_only_the_two_read_rpcs():
    sql = (ROOT / "migrations" / "002_worker_reprocess_all.sql").read_text(encoding="utf-8")
    lowered = sql.lower()

    assert "create or replace function public.worker_fetch_batch(" in lowered
    assert "create or replace function public.worker_counts(" in lowered
    assert "'*' = any (coalesce(p_reasons, array[]::text[]))" in lowered
    assert "or reason = any (coalesce(p_reasons, array[]::text[]))" in lowered
    assert lowered.count("security definer") >= 2
    assert lowered.count("set search_path = public, pg_temp") >= 2
    assert "order by id asc" in lowered
    assert "limit least(greatest(coalesce(p_limit, 100), 1), 500)" in lowered

    # Existing signatures, ordering and grant model are preserved.
    assert "worker_fetch_batch(bigint, integer, text[])" in lowered
    assert "worker_counts(text[])" in lowered
    assert "grant execute on function public.worker_fetch_batch(bigint, integer, text[]) to service_role;" in lowered
    assert "grant execute on function public.worker_counts(text[]) to service_role;" in lowered
    assert "from public, anon, authenticated" in lowered

    # No table/policy/data mutation, and no other RPC is touched.
    for forbidden in ("alter table", "drop table", "insert into", "delete from", "create table"):
        assert forbidden not in lowered, forbidden
    for untouched in (
        "worker_mark_unmatched",
        "worker_record_failure",
        "worker_clear_failure",
        "worker_list_failures",
        "worker_set_state",
        "worker_get_state",
        "tmdb_cache_put",
        "tmdb_cache_get",
        "move_unmatched_share_to_movie",
    ):
        assert f"function public.{untouched}" not in lowered, untouched


# 4. All-scope uses an execution-specific worker name. ----------------------------


def test_all_scope_uses_execution_specific_worker_name():
    all_cfg = Config.from_env(
        base_env(
            SCOPE="all",
            GITHUB_RUN_ID="77",
            GITHUB_RUN_ATTEMPT="3",
            WORKER_NAME=NORMAL_WORKER_NAME,
        )
    )
    assert all_cfg.worker_name == f"{EXECUTION_WORKER_PREFIX}_77_3"
    assert all_cfg.worker_name != NORMAL_WORKER_NAME

    normal_cfg = Config.from_env(
        base_env(SCOPE="eligible", GITHUB_RUN_ID="77", GITHUB_RUN_ATTEMPT="3")
    )
    assert normal_cfg.worker_name == NORMAL_WORKER_NAME


def test_worker_name_has_a_safe_local_fallback():
    assert execution_worker_name("all", {}) == f"{EXECUTION_WORKER_PREFIX}_local_1"
    assert execution_worker_name("eligible", {}) == NORMAL_WORKER_NAME


# 5. Two executions receive different checkpoint namespaces. ---------------------


def test_two_executions_get_different_checkpoint_namespaces():
    first = execution_worker_name("all", {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"})
    second_attempt = execution_worker_name("all", {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "2"})
    second_run = execution_worker_name("all", {"GITHUB_RUN_ID": "101", "GITHUB_RUN_ATTEMPT": "1"})

    assert len({first, second_attempt, second_run}) == 3
    assert (
        execution_worker_name("eligible", {"GITHUB_RUN_ID": "100", "GITHUB_RUN_ATTEMPT": "1"})
        == NORMAL_WORKER_NAME
    )

    # A completed first execution cannot leak its cursor into the next one.
    finished = CheckpointStore(FakeWriter(), first)
    next_store = CheckpointStore(FakeWriter(), second_attempt)
    assert finished.worker_name != next_store.worker_name


# 6. Every new all-scope execution starts from cursor "0". -----------------------


def test_every_all_scope_execution_starts_from_cursor_zero():
    loaded = WorkerState(worker_name="stale", cursor_id=999, status="completed")

    fresh = state_for_execution("all", "exec-1", loaded)
    assert fresh.worker_name == "exec-1"
    assert fresh.cursor_id == 0
    assert fresh.status == "idle"

    preserved = state_for_execution("eligible", NORMAL_WORKER_NAME, loaded)
    assert preserved.cursor_id == 999
    assert preserved.status == "completed"
    assert preserved.worker_name == "stale"


# 7. Batches within one execution continue using the same checkpoint. ------------


def test_batches_within_execution_share_its_checkpoint():
    rows = [[matrix_row(1, "a1"), matrix_row(2, "a2")], [matrix_row(3, "a3"), matrix_row(4, "a4")]]
    writer = FakeWriter(batches=rows)
    cfg = make_config(
        scope="all", mode="run", confirm_all_run=True,
        batch_size=2, max_batches=5, max_records=100,
    )
    checkpoint = CheckpointStore(writer, cfg.worker_name)

    stats = run_worker(
        cfg,
        tmdb=matched_tmdb(),
        writer=writer,
        checkpoint=checkpoint,
        state=state_for_execution(
            cfg.scope, cfg.worker_name, WorkerState(worker_name=cfg.worker_name, cursor_id=777)
        ),
    )

    fetch_calls = [call for call in writer.calls if call[0] == "fetch_batch"]
    assert [call[1] for call in fetch_calls] == [0, 2, 4]
    assert all(call[3] == (WILDCARD_REASON,) for call in fetch_calls)

    assert len({call[0] for call in writer.set_state_calls}) == 1
    assert all(call[0] == cfg.worker_name for call in writer.set_state_calls)
    cursors = [call[1] for call in writer.set_state_calls]
    assert cursors == sorted(cursors)
    assert cursors[-1] == 4
    assert stats.checkpoint_position == 4
    assert stats.records_processed == 4
    assert all(call[1] == (WILDCARD_REASON,) for call in writer.calls if call[0] == "counts")


# 8. All-scope does not read or modify the shared failure ledger. ----------------


def test_all_scope_never_touches_the_shared_failure_ledger():
    row = matrix_row(5, "ledger1")
    failure = {"share_key": "ledger1", "payload": row, "attempts": 1}
    writer = FakeWriter(batches=[[row]], failures=[failure])
    cfg = make_config(scope="all", mode="run", confirm_all_run=True, batch_size=10, max_batches=1)

    stats = run_worker(
        cfg,
        tmdb=matched_tmdb(),
        writer=writer,
        checkpoint=CheckpointStore(writer, cfg.worker_name),
        state=state_for_execution(cfg.scope, cfg.worker_name, WorkerState(worker_name=cfg.worker_name)),
    )

    assert stats.failure_retries == 0
    assert not any(
        call[0] in {"list_failures", "record_failure", "clear_failure"} for call in writer.calls
    )
    assert writer.failures == [failure]
    assert writer.failures_recorded == []
    assert writer.failures_cleared == []
    assert stats.records_processed == 1


def test_all_scope_does_not_record_tmdb_failures_in_the_ledger():
    writer = FakeWriter(batches=[[matrix_row(6, "failed1")]])
    cfg = make_config(scope="all", mode="run", confirm_all_run=True, batch_size=10, max_batches=1)

    stats = run_worker(
        cfg,
        tmdb=FailingTMDB(),
        writer=writer,
        checkpoint=CheckpointStore(writer, cfg.worker_name),
        state=state_for_execution(cfg.scope, cfg.worker_name, WorkerState(worker_name=cfg.worker_name)),
    )

    assert stats.temporary_failures == 1
    assert stats.errors_sample, "useful error information must still be reported"
    assert writer.failures_recorded == []
    assert not any(call[0] in {"record_failure", "clear_failure"} for call in writer.calls)


# 9. Normal eligible mode retains existing failure-ledger behavior. --------------


def test_eligible_mode_retains_failure_ledger_retry_and_clear():
    row = matrix_row(5, "a1")
    writer = FakeWriter(batches=[[]], failures=[{"share_key": "a1", "payload": row, "attempts": 1}])
    cfg = make_config(scope="eligible", mode="run", batch_size=10, max_batches=1)

    stats = run_worker(
        cfg,
        tmdb=matched_tmdb(),
        writer=writer,
        checkpoint=CheckpointStore(writer, cfg.worker_name),
        state=state_for_execution(cfg.scope, cfg.worker_name, WorkerState(worker_name=cfg.worker_name)),
    )

    assert stats.failure_retries == 1
    assert writer.failures_cleared == ["a1"]
    assert any(call[0] == "list_failures" for call in writer.calls)


# 10. Dry-run performs no database writes or checkpoint updates. -----------------


def test_all_scope_dry_run_scans_all_rows_and_writes_nothing():
    rows = [
        matrix_row(1, "a1"),
        make_row(
            id=2,
            share_key="b2",
            share_url="https://www.febbox.com/share/b2",
            cleaned_title="Nonexistent Film",
        ),
    ]
    writer = FakeWriter(batches=[rows], failures=[{"share_key": "z", "payload": matrix_row(9, "z"), "attempts": 1}])
    cfg = make_config(scope="all", mode="dry_run", batch_size=10, max_batches=1)

    stats = run_worker(
        cfg,
        tmdb=matched_tmdb(),
        writer=writer,
        checkpoint=CheckpointStore(writer, cfg.worker_name),
        state=state_for_execution(cfg.scope, cfg.worker_name, WorkerState(worker_name=cfg.worker_name)),
    )

    assert stats.records_discovered == 2
    assert stats.records_processed == 2
    assert stats.would_move == 1
    assert stats.would_keep == 1
    assert stats.movies_matched == 1
    assert stats.left_unmatched == 1
    assert len(stats.dry_run_sample) == 2

    write_calls = {
        "move_share",
        "mark_unmatched",
        "set_state",
        "record_failure",
        "clear_failure",
        "cache_put",
    }
    assert not any(call[0] in write_calls for call in writer.calls)
    assert not any(call[0] == "list_failures" for call in writer.calls)
    assert writer.states == []
    assert writer.failures_recorded == []
    assert writer.failures_cleared == []
    assert writer.cache_entries == {}

    fetch_calls = [call for call in writer.calls if call[0] == "fetch_batch"]
    assert fetch_calls and fetch_calls[0][3] == (WILDCARD_REASON,)


# 11. Existing TMDB year-based matching remains intact. --------------------------


def test_tmdb_movie_and_tv_search_use_their_year_parameters():
    class Capture:
        def __init__(self):
            self.params = []

        def get(self, path, params):
            self.params.append((path, dict(params)))
            return {"results": []}

    capture = Capture()
    tmdb = TMDBClient(api_key="x", http=None, cache=TmdbCache(seed_path=None, remote=None))
    tmdb.get = capture.get

    tmdb.search_movie("The Matrix", 1999)
    tmdb.search_tv("Breaking Bad", 2008)

    movie_params = [params for path, params in capture.params if path == "/search/movie"][0]
    tv_params = [params for path, params in capture.params if path == "/search/tv"][0]
    assert movie_params["year"] == 1999
    assert "first_air_date_year" not in movie_params
    assert tv_params["first_air_date_year"] == 2008
    assert "year" not in tv_params


def test_year_is_extracted_from_source_name_and_cleaned_title():
    title, uploader, year_hint, media_hint = prepare_title(
        "The Matrix", "The.Matrix.1999.1080p.WEB-DL.x264 Shared by Tester", None
    )
    assert title == "The Matrix"
    assert year_hint == 1999
    assert uploader == "Tester"

    _, _, year_from_cleaned, _ = prepare_title("The Matrix (1999)", "", None)
    assert year_from_cleaned == 1999


def test_year_fallback_and_fresh_clean_title_are_preserved():
    def results(query, year):
        if year is None and query == "The Matrix":
            return [movie(603, "The Matrix", 1999)]
        return []

    tmdb = FakeTMDB(movie_results=results, movie_details={603: details(603, "The Matrix", 1999)})
    result = pick_best_match(tmdb, "The Matrix", 1999, None)
    assert result.match is not None
    assert result.match["year"] == 1999
    assert ("movie", "The Matrix", 1999) in tmdb.searches
    assert ("movie", "The Matrix", None) in tmdb.searches


# Actions summary ----------------------------------------------------------------


def test_all_scope_summary_shows_worker_and_scope(tmp_path, monkeypatch):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    cfg = make_config(scope="all", mode="dry_run", worker_name=f"{EXECUTION_WORKER_PREFIX}_42_1")

    stats = RunStats(mode="dry_run")
    stats.records_discovered = 3
    stats.records_processed = 3
    stats.would_move = 2
    stats.would_keep = 1
    stats.movies_matched = 2
    stats.left_unmatched = 1
    stats.errors_sample.append({"share_key": "x", "error": "boom"})
    stats.finish()
    _write_step_summary(stats, cfg)

    text = summary.read_text(encoding="utf-8")
    assert "Scope: **all**" in text
    assert f"Worker: `{cfg.worker_name}`" in text
    assert "fresh full scan" in text
    assert "| Records processed | 3 |" in text
    assert "| Movies matched | 2 |" in text
    assert "| Left unmatched | 1 |" in text
    assert "Error sample" in text


def test_load_pending_work_can_skip_the_ledger():
    failure = {"share_key": "keep", "attempts": 1}
    writer = FakeWriter(batches=[[matrix_row(1, "a1")]], failures=[failure])

    failures, batch, error = _load_pending_work(
        writer, 0, (WILDCARD_REASON,), 10, use_failure_ledger=False
    )

    assert failures == []
    assert batch and batch[0]["share_key"] == "a1"
    assert error is None
    assert not any(call[0] == "list_failures" for call in writer.calls)


# Pause/resume is explicit for scope=all ----------------------------------------


def test_all_scope_rejects_pause_and_resume_with_a_clear_config_error():
    for mode in ("pause", "resume"):
        cfg = Config.from_env(base_env(SCOPE="all", MODE=mode))
        with pytest.raises(ValueError, match="not supported with scope=all"):
            cfg.validate()


def test_eligible_pause_and_resume_remain_fully_available():
    for mode in ("pause", "resume"):
        cfg = Config.from_env(base_env(SCOPE="eligible", MODE=mode))
        cfg.validate()
        assert cfg.mode == mode
        assert cfg.use_failure_ledger is True
        assert cfg.worker_name == NORMAL_WORKER_NAME


def test_status_is_available_for_both_scopes():
    for scope in ("eligible", "all"):
        cfg = Config.from_env(base_env(SCOPE=scope, MODE="status"))
        cfg.validate()
        assert cfg.mode == "status"


def test_all_scope_recommendations_never_claim_a_resume():
    cfg = make_config(scope="all", mode="run", confirm_all_run=True)
    texts = (
        _interrupted_recommendation(cfg, before_processing=True),
        _interrupted_recommendation(cfg),
        _recommendation(cfg, RunStats(mode="run"), None, True),
    )
    for text in texts:
        assert "resume" not in text.lower()
        assert "fresh full scan" in text
        assert "id=0" in text


def test_eligible_interruption_recommendations_are_unchanged():
    cfg = make_config(scope="eligible", mode="run")
    assert "resumes from the saved checkpoint" in _interrupted_recommendation(
        cfg, before_processing=True
    )
    assert "resumes from its own saved checkpoint" in _interrupted_recommendation(cfg)


def test_all_scope_dry_run_recommendation_mentions_confirmation():
    cfg = make_config(scope="all", mode="dry_run")
    assert "confirm_all_run=true" in _recommendation(cfg, RunStats(mode="dry_run"), None, False)


# Explicit confirmation before a real all-scope run -----------------------------


def test_all_scope_run_without_confirmation_is_rejected():
    cfg = Config.from_env(base_env(SCOPE="all", MODE="run"))
    assert cfg.confirm_all_run is False
    with pytest.raises(ValueError, match="CONFIRM_ALL_RUN=true"):
        cfg.validate()


def test_all_scope_run_with_confirmation_is_allowed():
    cfg = Config.from_env(base_env(SCOPE="all", MODE="run", CONFIRM_ALL_RUN="true"))
    assert cfg.confirm_all_run is True
    cfg.validate()
    assert cfg.public_dict()["confirm_all_run"] is True


def test_all_scope_dry_run_does_not_require_confirmation():
    cfg = Config.from_env(base_env(SCOPE="all", MODE="dry_run"))
    cfg.validate()
    assert cfg.confirm_all_run is False
    assert cfg.dry_run is True


def test_eligible_mode_is_unaffected_by_confirmation():
    for flag in (None, "false", "true"):
        env = base_env(SCOPE="eligible", MODE="run")
        if flag is not None:
            env["CONFIRM_ALL_RUN"] = flag
        cfg = Config.from_env(env)
        cfg.validate()
        assert cfg.use_failure_ledger is True
        assert cfg.worker_name == NORMAL_WORKER_NAME


def test_worker_workflow_checks_confirmation_before_starting_the_worker():
    doc, triggers = load_workflow("worker.yml")
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert inputs["confirm_all_run"]["type"] == "boolean"
    assert inputs["confirm_all_run"]["default"] is False
    assert "authorize database writes" in inputs["confirm_all_run"]["description"]

    job_env = doc["jobs"]["worker"]["env"]
    assert "confirm_all_run" in str(job_env["CONFIRM_ALL_RUN"])

    steps = doc["jobs"]["worker"]["steps"]
    names = [step.get("name") for step in steps]
    assert "Verify all-scope authorization" in names
    assert names.index("Verify all-scope authorization") < names.index("Run worker")
    script = steps[names.index("Verify all-scope authorization")]["run"]
    assert 'if [ "$SCOPE" = "all" ] && [ "$MODE" = "run" ]' in script
    assert 'if [ "$CONFIRM_ALL_RUN" != "true" ]' in script
    assert "exit 1" in script


def test_scheduled_runs_cannot_enter_all_scope():
    doc, triggers = load_workflow("worker.yml")
    assert triggers["schedule"][0]["cron"] == "7,22,37,52 * * * *"
    scope_expr = str(doc["jobs"]["worker"]["env"]["SCOPE"])
    assert "github.event_name == 'schedule'" in scope_expr
    assert "'eligible'" in scope_expr
    assert "github.event.inputs.scope" in scope_expr
    # A schedule event has no workflow_dispatch inputs, so the forced branch is
    # the only way its scope can be resolved, and confirmation stays irrelevant.
    scheduled_cfg = Config.from_env(
        base_env(SCOPE="eligible", MODE="run", CONFIRM_ALL_RUN="false")
    )
    scheduled_cfg.validate()


# Safe offline CI workflow ------------------------------------------------------


def test_ci_workflow_is_offline_and_never_starts_the_worker():
    doc, triggers = load_workflow("tests.yml")
    assert "pull_request" in triggers
    assert set(triggers["push"]["branches"]) == {"main", "feature/reprocess-all-unmatched"}
    assert doc["permissions"]["contents"] == "read"

    steps = doc["jobs"]["tests"]["steps"]
    scripts = "\n".join(str(step.get("run", "")) for step in steps)
    for command in (
        "python -m pytest -q",
        "python scripts/validate_workflow.py",
        "python -m compileall -q worker scripts",
    ):
        assert command in scripts, command
    assert "python -m worker.main" not in scripts
    assert "SUPABASE" not in scripts
    assert "TMDB" not in scripts
    assert "secrets." not in str(doc)

    serialized = str(doc)
    assert "setup-python@v5" in serialized
    assert 'python-version' in serialized and "3.12" in serialized
