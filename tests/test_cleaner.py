from worker.cleaner import (
    clean_source_name,
    extract_year_hint,
    is_unidentifiable_name,
    normalize_title,
    prepare_title,
)


def test_normalize_accents_and_case():
    assert normalize_title("Amélie") == "amelie"
    assert normalize_title("  The  MATRIX  ") == "the matrix"


def test_normalize_ampersand_and_apostrophes():
    assert normalize_title("Tom & Jerry") == "tom and jerry"
    assert normalize_title("Don't Look Up") == "dont look up"
    assert normalize_title("Schindler’s List") == "schindlers list"


def test_normalize_punctuation():
    assert normalize_title("Spider-Man: No Way Home") == "spider man no way home"


def test_extract_year_hint_parentheses_and_plain():
    assert extract_year_hint("Movie (2019)") == 2019
    assert extract_year_hint("Movie 1999 1080p") == 1999
    assert extract_year_hint("No year here") is None
    assert extract_year_hint("Movie 1800") is None


def test_clean_release_name_movie():
    cleaned = clean_source_name("The.Matrix.1999.1080p.BluRay.x264-GROUP")
    assert cleaned.title == "The Matrix"
    assert cleaned.year_hint == 1999
    assert cleaned.media_hint is None


def test_clean_tv_episode():
    cleaned = clean_source_name("Breaking.Bad.S01E02.720p.WEB-DL")
    assert cleaned.title == "Breaking Bad"
    assert cleaned.season == 1
    assert cleaned.episode == 2
    assert cleaned.media_hint == "tv"


def test_clean_shared_by_uploader():
    cleaned = clean_source_name("Inception Shared by Alice")
    assert cleaned.title == "Inception"
    assert cleaned.uploader == "Alice"


def test_clean_garbage_returns_none():
    cleaned = clean_source_name("????????")
    assert cleaned.title is None
    assert is_unidentifiable_name("????????") is True


def test_prepare_title_falls_back_to_source_name():
    title, uploader, year, media = prepare_title(None, "The.Matrix.1999.1080p", None)
    assert title == "The Matrix"
    assert uploader is None
    assert year == 1999


def test_prepare_title_keeps_existing_cleaned_title():
    title, uploader, year, media = prepare_title("Inception", "Inception Shared by Bob", None)
    assert title == "Inception"
    assert uploader == "Bob"


def test_prepare_title_year_from_cleaned_title():
    title, _uploader, year, _media = prepare_title("Parasite (2019)", "Parasite", None)
    assert title == "Parasite (2019)"
    assert year == 2019
