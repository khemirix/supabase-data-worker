"""TMDB v3/v4 client and conservative matching.

The scoring and confidence rules are ported unchanged from the original
enrich_from_tmdb.py. The client adds timeouts, rate limiting, retries and a
portable cache.
"""

from __future__ import annotations

import logging
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .cache import TmdbCache
from .cleaner import normalize_title
from .http import HttpClient, HttpConnectionError

TMDB_BASE = "https://api.themoviedb.org/3"


class TMDBError(RuntimeError):
    def __init__(self, status: int, message: str = "") -> None:
        super().__init__(f"TMDB request failed with status {status}")
        self.status = status
        self.message = message


@dataclass
class MatchResult:
    match: Optional[Dict[str, Any]]
    reason: str


@dataclass
class TMDBClient:
    api_key: str
    http: HttpClient
    cache: TmdbCache
    min_interval: float = 0.26
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("worker.tmdb"))
    sleep: Any = time.sleep
    _last_call: float = 0.0

    @property
    def uses_bearer(self) -> bool:
        token = (self.api_key or "").strip()
        return token.startswith("eyJ") and token.count(".") == 2

    def _throttle(self) -> None:
        if self.min_interval <= 0:
            return
        now = time.time()
        wait = self.min_interval - (now - self._last_call)
        if wait > 0:
            self.sleep(wait)
        self._last_call = time.time()

    @staticmethod
    def cache_key(path: str, params: Dict[str, Any]) -> str:
        items = sorted((k, str(v)) for k, v in params.items() if k != "api_key")
        return path + "?" + urllib.parse.urlencode(items)

    def search_keys(self, query: str, year: Optional[int]) -> List[str]:
        keys: List[str] = []
        for media_type in ("movie", "tv"):
            base = {
                "query": query,
                "include_adult": "false",
                "language": "en-US",
                "page": 1,
            }
            if year:
                ykey = "year" if media_type == "movie" else "first_air_date_year"
                keys.append(self.cache_key(f"/search/{media_type}", {**base, ykey: year}))
            keys.append(self.cache_key(f"/search/{media_type}", base))
        return list(dict.fromkeys(keys))

    def get(self, path: str, params: Dict[str, Any]) -> Any:
        key = self.cache_key(path, params)
        cached = self.cache.get(key)
        if cached is not None:
            return cached

        query = dict(params)
        headers = {"Accept": "application/json"}
        if self.uses_bearer:
            headers["Authorization"] = f"Bearer {self.api_key}"
        else:
            query["api_key"] = self.api_key

        url = TMDB_BASE + path + "?" + urllib.parse.urlencode(query)
        self._throttle()

        try:
            response = self.http.request(
                "GET",
                url,
                headers=headers,
                context=f"tmdb:{path}",
            )
        except HttpConnectionError as exc:
            raise TMDBError(0, str(exc)) from exc

        if response.status == 200:
            try:
                data = response.json()
            except ValueError as exc:
                raise TMDBError(200, "invalid json") from exc
            self.cache.put(key, data)
            return data
        if response.status == 404:
            data = {"__error__": 404}
            self.cache.put(key, data)
            return data
        raise TMDBError(response.status, response.text[:300])

    def search_movie(self, query: str, year: Optional[int] = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "query": query,
            "include_adult": "false",
            "language": "en-US",
            "page": 1,
        }
        if year:
            params["year"] = year
        data = self.get("/search/movie", params)
        return (data or {}).get("results", []) or []

    def search_tv(self, query: str, year: Optional[int] = None) -> List[Dict[str, Any]]:
        params: Dict[str, Any] = {
            "query": query,
            "include_adult": "false",
            "language": "en-US",
            "page": 1,
        }
        if year:
            params["first_air_date_year"] = year
        data = self.get("/search/tv", params)
        return (data or {}).get("results", []) or []

    def movie_details(self, movie_id: int) -> Dict[str, Any]:
        return self.get(f"/movie/{movie_id}", {"language": "en-US"})

    def tv_details(self, tv_id: int) -> Dict[str, Any]:
        return self.get(f"/tv/{tv_id}", {"language": "en-US"})


def candidate_titles(item: Dict[str, Any], media_type: str) -> List[str]:
    if media_type == "movie":
        return [item.get("title") or "", item.get("original_title") or ""]
    return [item.get("name") or "", item.get("original_name") or ""]


def candidate_year(item: Dict[str, Any], media_type: str) -> Optional[int]:
    date = (item.get("release_date") if media_type == "movie" else item.get("first_air_date")) or ""
    if len(date) >= 4 and date[:4].isdigit():
        return int(date[:4])
    return None


def score_candidate(
    cleaned: str,
    year_hint: Optional[int],
    item: Dict[str, Any],
    media_type: str,
    media_hint: Optional[str],
) -> Tuple[int, Dict[str, Any]]:
    ntarget = normalize_title(cleaned)
    titles = candidate_titles(item, media_type)
    norm_titles = [normalize_title(t) for t in titles if t]
    score = 0

    if ntarget and ntarget in norm_titles:
        score += 100
    else:
        for nt in norm_titles:
            if not nt:
                continue
            if ntarget and len(ntarget) >= 5 and (nt == ntarget or nt.replace(" ", "") == ntarget.replace(" ", "")):
                score += 95
                break
            if ntarget and len(ntarget) >= 8 and (ntarget in nt or nt in ntarget):
                ratio = min(len(ntarget), len(nt)) / max(len(ntarget), len(nt))
                if ratio >= 0.85:
                    score += 70
                elif ratio >= 0.7:
                    score += 45

    cy = candidate_year(item, media_type)
    if year_hint:
        if cy == year_hint:
            score += 25
        elif cy is not None and abs(cy - year_hint) == 1:
            score += 10
        elif cy is not None and abs(cy - year_hint) > 1:
            score -= 15

    if media_hint and media_hint == media_type:
        score += 10

    pop = float(item.get("popularity") or 0)
    score += min(pop / 100.0, 3.0)
    return score, {"norm_titles": norm_titles, "candidate_year": cy, "popularity": pop}


def is_confident(
    best: Tuple[float, Dict[str, Any], Dict[str, Any], str],
    second: Optional[Tuple[float, Dict[str, Any], Dict[str, Any], str]],
    cleaned: str,
    year_hint: Optional[int],
) -> bool:
    score, meta, _item, _mt = best
    ntarget = normalize_title(cleaned)
    if not ntarget:
        return False
    exact = ntarget in meta["norm_titles"]
    cy = meta["candidate_year"]

    if not exact:
        return False

    if year_hint is not None:
        if cy is not None and abs(cy - year_hint) > 1:
            return False
        if cy is None:
            if second is not None and (score - second[0]) < 15:
                return False
    else:
        if len(ntarget) <= 6:
            if second is None or (score - second[0]) < 15:
                return False
        if cy is None:
            if second is not None and (score - second[0]) < 20:
                return False
            if score < 110:
                return False

    if second is not None:
        s2, meta2, _item2, _mt2 = second
        if (score - s2) < 8:
            if ntarget in meta2["norm_titles"]:
                return False
            if (score - s2) < 5:
                return False
    return score >= 100 or (exact and score >= 90)


def pick_best_match(
    tmdb: TMDBClient,
    cleaned_title: str,
    year_hint: Optional[int],
    media_hint: Optional[str],
) -> MatchResult:
    if not cleaned_title:
        return MatchResult(None, "unidentifiable_name")

    movie_results = tmdb.search_movie(cleaned_title, year_hint)
    tv_results = tmdb.search_tv(cleaned_title, year_hint)

    if year_hint and not movie_results and not tv_results:
        movie_results = tmdb.search_movie(cleaned_title, None)
        tv_results = tmdb.search_tv(cleaned_title, None)

    scored: List[Tuple[float, Dict[str, Any], Dict[str, Any], str]] = []
    for item in movie_results[:10]:
        score, meta = score_candidate(cleaned_title, year_hint, item, "movie", media_hint)
        scored.append((score, meta, item, "movie"))
    for item in tv_results[:10]:
        score, meta = score_candidate(cleaned_title, year_hint, item, "tv", media_hint)
        scored.append((score, meta, item, "tv"))
    scored.sort(key=lambda entry: entry[0], reverse=True)

    if not scored:
        return MatchResult(None, "tmdb_no_results")

    best = scored[0]
    second = scored[1] if len(scored) > 1 else None
    if not is_confident(best, second, cleaned_title, year_hint):
        return MatchResult(None, "ambiguous_or_low_confidence")

    _score, _meta, item, media_type = best
    tmdb_id = item.get("id")
    if not tmdb_id:
        return MatchResult(None, "tmdb_missing_id")

    details = tmdb.movie_details(tmdb_id) if media_type == "movie" else tmdb.tv_details(tmdb_id)
    if not isinstance(details, dict) or details.get("__error__"):
        return MatchResult(None, "tmdb_details_error")

    if media_type == "movie":
        title = details.get("title") or item.get("title")
        original_title = details.get("original_title") or item.get("original_title")
        release_date = details.get("release_date") or item.get("release_date") or None
    else:
        title = details.get("name") or item.get("name")
        original_title = details.get("original_name") or item.get("original_name")
        release_date = details.get("first_air_date") or item.get("first_air_date") or None

    year = None
    if release_date and len(str(release_date)) >= 4 and str(release_date)[:4].isdigit():
        year = int(str(release_date)[:4])

    if year_hint is not None and year is not None and abs(year - year_hint) > 1:
        return MatchResult(None, "year_mismatch")

    ntarget = normalize_title(cleaned_title)
    ndetails = [normalize_title(title or ""), normalize_title(original_title or "")]
    if ntarget not in ndetails:
        ok = False
        for nd in ndetails:
            if nd and len(ntarget) >= 5 and nd.replace(" ", "") == ntarget.replace(" ", ""):
                ok = True
                break
        if not ok:
            return MatchResult(None, "details_title_mismatch")

    match = {
        "tmdb_id": int(tmdb_id),
        "media_type": media_type,
        "title": title,
        "original_title": original_title,
        "release_date": release_date or None,
        "year": year,
        "poster_path": details.get("poster_path") or item.get("poster_path"),
        "overview": details.get("overview") or item.get("overview"),
        "normalized_title": normalize_title(title or cleaned_title),
        "confidence_score": round(float(best[0]), 2),
    }
    return MatchResult(match, "matched")
