from worker.validators import (
    deduplicate_rows,
    detect_duplicates,
    is_valid_iso_date,
    parse_share_url,
    validate_match,
    validate_record,
)


def test_parse_valid_share_url():
    url, key = parse_share_url("https://www.febbox.com/share/AbC_123")
    assert url == "https://www.febbox.com/share/AbC_123"
    assert key == "AbC_123"


def test_parse_normalizes_scheme_and_host():
    url, key = parse_share_url("http://febbox.com/share/xyz789")
    assert url == "https://www.febbox.com/share/xyz789"
    assert key == "xyz789"


def test_parse_rejects_other_urls():
    assert parse_share_url("https://example.com/share/abc") == (None, None)
    assert parse_share_url("not a url") == (None, None)
    assert parse_share_url("") == (None, None)


def test_validate_record_ok():
    result = validate_record(
        {
            "share_key": "abc123",
            "share_url": "https://www.febbox.com/share/abc123",
            "source_name": "Movie Shared by User",
        }
    )
    assert result.ok
    assert result.share_key == "abc123"
    assert result.normalized_url == "https://www.febbox.com/share/abc123"


def test_validate_record_key_url_mismatch():
    result = validate_record(
        {
            "share_key": "other",
            "share_url": "https://www.febbox.com/share/abc123",
            "source_name": "Movie",
        }
    )
    assert not result.ok
    assert "share_key_url_mismatch" in result.errors


def test_validate_record_missing_fields():
    result = validate_record({"share_key": "", "share_url": "", "source_name": ""})
    assert not result.ok
    assert "invalid_share_url" in result.errors
    assert "missing_share_key" in result.errors
    assert "missing_source_name" in result.errors


def test_validate_match_ok():
    result = validate_match(
        {
            "tmdb_id": 603,
            "media_type": "movie",
            "title": "The Matrix",
            "year": 1999,
            "release_date": "1999-03-31",
        }
    )
    assert result.ok


def test_validate_match_rejects_bad_values():
    result = validate_match(
        {
            "tmdb_id": 0,
            "media_type": "book",
            "title": "",
            "year": 1200,
            "release_date": "not-a-date",
        }
    )
    assert not result.ok
    assert set(result.errors) >= {
        "invalid_tmdb_id",
        "invalid_media_type",
        "missing_title",
        "invalid_year_range",
        "invalid_release_date",
    }


def test_iso_date():
    assert is_valid_iso_date("2024-02-29")
    assert not is_valid_iso_date("2024-13-01")
    assert not is_valid_iso_date("")


def test_detect_duplicates_and_dedupe():
    rows = [
        {"share_key": "a", "share_url": "https://www.febbox.com/share/a"},
        {"share_key": "a", "share_url": "https://www.febbox.com/share/a"},
        {"share_key": "b", "share_url": "https://www.febbox.com/share/b"},
    ]
    duplicates = detect_duplicates(rows)
    assert duplicates["share_keys"] == ["a"]
    assert duplicates["share_urls"] == ["https://www.febbox.com/share/a"]

    kept, skipped = deduplicate_rows(rows)
    assert len(kept) == 2
    assert skipped == 1
