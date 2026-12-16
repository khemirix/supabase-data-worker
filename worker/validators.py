"""Record, URL, and match validation.

Nothing here writes to the database. These checks decide whether a record is
safe to process and whether a TMDB match is safe to persist.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

SHARE_URL_RE = re.compile(r"^https://www\.febbox\.com/share/([A-Za-z0-9_-]+)$")
SHARE_URL_LOOSE_RE = re.compile(
    r"^(?:https?://)?(?:www\.)?febbox\.com/share/([A-Za-z0-9_-]+)/?$",
    re.IGNORECASE,
)

VALID_MEDIA_TYPES = ("movie", "tv")
MIN_YEAR = 1870
MAX_YEAR = 2100


@dataclass
class RecordValidation:
    ok: bool
    share_key: Optional[str] = None
    normalized_url: Optional[str] = None
    errors: List[str] = field(default_factory=list)


@dataclass
class MatchValidation:
    ok: bool
    errors: List[str] = field(default_factory=list)


def parse_share_url(url: Optional[str]) -> Tuple[Optional[str], Optional[str]]:
    """Return (normalized_url, share_key) or (None, None).

    Only exact FebBox share URLs are accepted. The scheme/host may be
    normalized (http -> https, missing www), but the path is not invented.
    """
    if not url:
        return None, None
    value = str(url).strip()
    match = SHARE_URL_RE.match(value)
    if match:
        key = match.group(1)
        return f"https://www.febbox.com/share/{key}", key
    loose = SHARE_URL_LOOSE_RE.match(value)
    if loose:
        key = loose.group(1)
        return f"https://www.febbox.com/share/{key}", key
    return None, None


def is_valid_share_url(url: Optional[str]) -> bool:
    normalized, _key = parse_share_url(url)
    return normalized is not None


def validate_record(row: Mapping[str, Any]) -> RecordValidation:
    errors: List[str] = []

    share_url = str(row.get("share_url") or "").strip()
    share_key = str(row.get("share_key") or "").strip()
    source_name = str(row.get("source_name") or "").strip()

    normalized_url, url_key = parse_share_url(share_url)
    if not normalized_url:
        errors.append("invalid_share_url")
    if not share_key:
        errors.append("missing_share_key")
    if url_key and share_key and url_key != share_key:
        errors.append("share_key_url_mismatch")
    if not source_name:
        errors.append("missing_source_name")

    return RecordValidation(
        ok=not errors,
        share_key=share_key or url_key,
        normalized_url=normalized_url,
        errors=errors,
    )


def validate_match(match: Mapping[str, Any]) -> MatchValidation:
    errors: List[str] = []

    tmdb_id = match.get("tmdb_id")
    if not isinstance(tmdb_id, int) or isinstance(tmdb_id, bool) or tmdb_id <= 0:
        errors.append("invalid_tmdb_id")

    if match.get("media_type") not in VALID_MEDIA_TYPES:
        errors.append("invalid_media_type")

    title = match.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append("missing_title")

    year = match.get("year")
    if year is not None:
        if not isinstance(year, int) or isinstance(year, bool):
            errors.append("invalid_year_type")
        elif year < MIN_YEAR or year > MAX_YEAR:
            errors.append("invalid_year_range")

    release_date = match.get("release_date")
    if release_date is not None:
        if not is_valid_iso_date(str(release_date)):
            errors.append("invalid_release_date")

    return MatchValidation(ok=not errors, errors=errors)


def is_valid_iso_date(value: str) -> bool:
    try:
        _dt.date.fromisoformat(value)
        return True
    except (ValueError, TypeError):
        return False


def detect_duplicates(rows: Iterable[Mapping[str, Any]]) -> Dict[str, List[str]]:
    """Return duplicate share keys and URLs within an iterable of rows."""
    seen_keys: Dict[str, int] = {}
    seen_urls: Dict[str, int] = {}
    duplicate_keys: List[str] = []
    duplicate_urls: List[str] = []

    for row in rows:
        key = str(row.get("share_key") or "").strip()
        url = str(row.get("share_url") or "").strip()
        if key:
            seen_keys[key] = seen_keys.get(key, 0) + 1
        if url:
            seen_urls[url] = seen_urls.get(url, 0) + 1

    for key, count in seen_keys.items():
        if count > 1:
            duplicate_keys.append(key)
    for url, count in seen_urls.items():
        if count > 1:
            duplicate_urls.append(url)

    return {"share_keys": duplicate_keys, "share_urls": duplicate_urls}


def deduplicate_rows(rows: Sequence[Mapping[str, Any]]) -> Tuple[List[Mapping[str, Any]], int]:
    """Keep the first occurrence of each share key/url, return (rows, skipped)."""
    seen_keys = set()
    seen_urls = set()
    kept: List[Mapping[str, Any]] = []
    skipped = 0

    for row in rows:
        key = str(row.get("share_key") or "").strip()
        url = str(row.get("share_url") or "").strip()
        if (key and key in seen_keys) or (url and url in seen_urls):
            skipped += 1
            continue
        if key:
            seen_keys.add(key)
        if url:
            seen_urls.add(url)
        kept.append(row)

    return kept, skipped
