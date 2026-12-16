from conftest import FakeTMDB

from worker.tmdb_matcher import is_confident, pick_best_match, score_candidate


def movie(tmdb_id, title, year, popularity=10.0):
    return {
        "id": tmdb_id,
        "title": title,
        "original_title": title,
        "release_date": f"{year}-01-01",
        "popularity": popularity,
    }


def tv(tmdb_id, name, year, popularity=10.0):
    return {
        "id": tmdb_id,
        "name": name,
        "original_name": name,
        "first_air_date": f"{year}-01-01",
        "popularity": popularity,
    }


def details_movie(tmdb_id, title, year):
    return {
        "id": tmdb_id,
        "title": title,
        "original_title": title,
        "release_date": f"{year}-01-01",
        "poster_path": "/p.jpg",
        "overview": "overview",
    }


def test_movie_match_with_year():
    tmdb = FakeTMDB(
        movie_results=[movie(603, "The Matrix", 1999)],
        movie_details={603: details_movie(603, "The Matrix", 1999)},
    )
    result = pick_best_match(tmdb, "The Matrix", 1999, None)
    assert result.match is not None
    assert result.match["tmdb_id"] == 603
    assert result.match["media_type"] == "movie"
    assert result.match["year"] == 1999


def test_tv_match():
    tmdb = FakeTMDB(
        tv_results=[tv(1396, "Breaking Bad", 2008)],
        tv_details={1396: {"id": 1396, "name": "Breaking Bad", "original_name": "Breaking Bad", "first_air_date": "2008-01-20"}},
    )
    result = pick_best_match(tmdb, "Breaking Bad", 2008, "tv")
    assert result.match is not None
    assert result.match["media_type"] == "tv"
    assert result.match["tmdb_id"] == 1396


def test_partial_title_is_rejected():
    tmdb = FakeTMDB(movie_results=[movie(603, "The Matrix", 1999)])
    result = pick_best_match(tmdb, "The Matrix Reloaded", 2003, None)
    assert result.match is None
    assert result.reason in {"ambiguous_or_low_confidence", "tmdb_no_results"}


def test_ambiguous_remake_is_rejected():
    tmdb = FakeTMDB(
        movie_results=[
            movie(1, "Solaris", 1972, popularity=20.0),
            movie(2, "Solaris", 2002, popularity=20.0),
        ]
    )
    result = pick_best_match(tmdb, "Solaris", None, None)
    assert result.match is None
    assert result.reason == "ambiguous_or_low_confidence"


def test_year_mismatch_is_rejected():
    tmdb = FakeTMDB(movie_results=[movie(603, "The Matrix", 1999)])
    result = pick_best_match(tmdb, "The Matrix", 2020, None)
    assert result.match is None
    assert result.reason == "ambiguous_or_low_confidence"


def test_no_results():
    tmdb = FakeTMDB()
    result = pick_best_match(tmdb, "Nonexistent Movie", 2020, None)
    assert result.match is None
    assert result.reason == "tmdb_no_results"


def test_fallback_without_year():
    def movie_results(query, year):
        return [] if year is not None else [movie(603, "The Matrix", 1999)]

    tmdb = FakeTMDB(
        movie_results=movie_results,
        movie_details={603: details_movie(603, "The Matrix", 1999)},
    )
    result = pick_best_match(tmdb, "The Matrix", 1999, None)
    assert result.match is not None
    assert result.match["tmdb_id"] == 603


def test_details_title_mismatch_is_rejected():
    tmdb = FakeTMDB(
        movie_results=[movie(603, "The Matrix", 1999)],
        movie_details={603: details_movie(603, "A Completely Different Film", 1999)},
    )
    result = pick_best_match(tmdb, "The Matrix", 1999, None)
    assert result.match is None
    assert result.reason == "details_title_mismatch"


def test_score_prefers_year_match():
    item = movie(1, "Dune", 2021)
    with_year, _ = score_candidate("Dune", 2021, item, "movie", None)
    wrong_year, _ = score_candidate("Dune", 1984, item, "movie", None)
    assert with_year > wrong_year


def test_is_confident_requires_exact_title():
    item = movie(1, "Dune", 2021)
    score, meta = score_candidate("Dune Part Two", 2021, item, "movie", None)
    best = (score, meta, item, "movie")
    assert is_confident(best, None, "Dune Part Two", 2021) is False
