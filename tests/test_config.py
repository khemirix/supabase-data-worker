import pytest

from worker.config import Config


def env(**overrides):
    base = {
        "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_SECRET_KEY": "sb_secret_test",
        "TMDB_API_KEY": "tmdb-test",
    }
    base.update(overrides)
    return base


def test_defaults():
    config = Config.from_env(env())
    assert config.mode == "run"
    assert config.batch_size == 100
    assert config.max_batches == 10
    assert config.max_records == 1000
    assert config.reasons == ("tmdb_not_identified_no_api_key",)


def test_dry_run_flag_sets_mode():
    config = Config.from_env(env(DRY_RUN="true"))
    assert config.mode == "dry_run"
    assert config.dry_run is True


def test_invalid_mode_rejected():
    config = Config.from_env(env(MODE="explode"))
    with pytest.raises(ValueError):
        config.validate()


def test_values_are_clamped():
    config = Config.from_env(env(BATCH_SIZE="9999", MAX_BATCHES="0", MAX_RECORDS="0"))
    assert config.batch_size == 500
    assert config.max_batches == 1
    assert config.max_records == 1


def test_reasons_are_parsed():
    config = Config.from_env(env(WORKER_REASONS="tmdb_no_results, ambiguous_or_low_confidence"))
    assert config.reasons == ("tmdb_no_results", "ambiguous_or_low_confidence")


def test_public_dict_masks_secrets():
    config = Config.from_env(env())
    public = config.public_dict()
    assert public["supabase_key"] == "***"
    assert public["tmdb_api_key"] == "***"
    assert "sb_secret_test" not in str(public)


def test_missing_secret_fails_validation():
    config = Config.from_env({"SUPABASE_URL": "https://example.supabase.co", "TMDB_API_KEY": "x"})
    with pytest.raises(ValueError):
        config.validate()
