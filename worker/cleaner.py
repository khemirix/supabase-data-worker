"""Title cleaning and normalization.

Ported from the proven logic in the original enrich_from_tmdb.py so the
matching rules do not silently change.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Optional, Tuple

SHARED_BY_RE = re.compile(r"\s+Shared\s+by\s+(.+?)\s*$", re.IGNORECASE)
EXTENSION_RE = re.compile(r"\.(mkv|mp4|avi|mov|wmv|m4v|ts|flv)$", re.IGNORECASE)
SEASON_EPISODE_RE = re.compile(r"\bS(\d{1,2})E(\d{1,3})\b", re.IGNORECASE)
SEASON_ONLY_RE = re.compile(r"\bS\d{1,2}\b", re.IGNORECASE)
YEAR_PAREN_RE = re.compile(r"[\(\[]((?:19|20)\d{2})[\)\]]")
YEAR_ANY_RE = re.compile(r"\b((?:19|20)\d{2})\b")

NOISE_RE = re.compile(
    r"\b("
    r"480p|720p|1080p|2160p|4k|uhd|hdr|hdrip|webrip|web[- ]?dl|webdl|bluray|brrip|bdrip|dvdrip|dvdscr|hdtv|cam|ts|tc|"
    r"x264|x265|h264|h265|hevc|av1|aac|ac3|dts|ddp?\d*\.?\d*|mp3|flac|"
    r"yify|rarbg|bokutox|galaxyrg|evo|ettv|pahe|yts|mx|"
    r"remux|proper|repack|extended|unrated|directors?\.cut|dc|limited|"
    r"amzn|nf|dsnp|hmax|atvp|ma|imax"
    r")\b",
    re.IGNORECASE,
)

GARBAGE_EXACT = {"not available", "n/a", "none", "null", "undefined"}


@dataclass(frozen=True)
class CleanedName:
    title: Optional[str]
    uploader: Optional[str]
    year_hint: Optional[int]
    media_hint: Optional[str]
    season: Optional[int]
    episode: Optional[int]


def normalize_title(value: str) -> str:
    """Normalize a title for exact, conservative matching.

    Keeps the same behavior as the original pipeline: NFKD accent folding,
    lowercase, '&' -> 'and', apostrophes removed, everything else collapsed
    to single spaces.
    """
    text = value or ""
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.lower()
    text = text.replace("&", " and ")
    text = re.sub(r"['`\u2019]", "", text)
    text = re.sub(r"[^a-z0-9]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def extract_year_hint(text: str) -> Optional[int]:
    if not text:
        return None
    match = YEAR_PAREN_RE.search(text)
    if match:
        return int(match.group(1))
    match = YEAR_ANY_RE.search(text)
    if match:
        year = int(match.group(1))
        if 1900 <= year <= 2035:
            return year
    return None


def is_unidentifiable_name(name: Optional[str]) -> bool:
    if name is None:
        return True
    value = name.strip()
    if not value:
        return True
    if value.lower() in GARBAGE_EXACT:
        return True
    if value.count("?") >= 4:
        return True
    letters = sum(1 for ch in value if ch.isalpha())
    non_ascii = sum(1 for ch in value if ord(ch) > 127)
    if len(value) > 0 and non_ascii / max(len(value), 1) > 0.4 and letters < 3:
        return True
    if letters == 0 and not any(ch.isdigit() for ch in value):
        return True
    return False


def clean_source_name(raw_name: str) -> CleanedName:
    """Extract title/uploader/year/media hints from a FebBox source name."""
    name = (raw_name or "").strip()
    uploader: Optional[str] = None

    shared = SHARED_BY_RE.search(name)
    if shared:
        uploader = shared.group(1).strip() or None
        name = name[: shared.start()].strip()

    name = EXTENSION_RE.sub("", name)

    season = episode = None
    season_episode = SEASON_EPISODE_RE.search(name)
    if season_episode:
        season = int(season_episode.group(1))
        episode = int(season_episode.group(2))

    year_hint = extract_year_hint(name)

    cleaned = name.replace(".", " ").replace("_", " ")

    if year_hint:
        year_match = re.search(r"[\(\[]?((?:19|20)\d{2})[\)\]]?", cleaned)
        if year_match:
            before = cleaned[: year_match.start()].strip(" -()[]")
            noise_match = NOISE_RE.search(before)
            if noise_match:
                before = before[: noise_match.start()].strip(" -()[]")
            title_candidate = before
        else:
            title_candidate = cleaned
    else:
        cut = len(cleaned)
        for noise_match in NOISE_RE.finditer(cleaned):
            cut = min(cut, noise_match.start())
        season_match = SEASON_EPISODE_RE.search(cleaned)
        if season_match:
            cut = min(cut, season_match.start())
        title_candidate = cleaned[:cut].strip(" -()[]")

    title_candidate = re.sub(r"\[[^\]]*\]", " ", title_candidate)
    title_candidate = re.sub(
        r"\([^\)]*(?:480p|720p|1080p|2160p|x264|x265|h264|h265)[^\)]*\)",
        " ",
        title_candidate,
        flags=re.IGNORECASE,
    )
    title_candidate = re.sub(r"^\S+@\s*", "", title_candidate)
    title_candidate = re.sub(r"\s+", " ", title_candidate).strip(" -()[]{}")

    if not title_candidate:
        soft = NOISE_RE.sub(" ", cleaned)
        soft = re.sub(r"\s+", " ", soft).strip(" -()[]{}")
        title_candidate = soft or ""

    title: Optional[str] = title_candidate or None
    if title and is_unidentifiable_name(title):
        title = None

    media_hint = "tv" if (season is not None or SEASON_ONLY_RE.search(name)) else None

    return CleanedName(
        title=title,
        uploader=uploader,
        year_hint=year_hint,
        media_hint=media_hint,
        season=season,
        episode=episode,
    )


def prepare_title(
    cleaned_title: Optional[str],
    source_name: Optional[str],
    uploader: Optional[str],
) -> Tuple[Optional[str], Optional[str], Optional[int], Optional[str]]:
    """Resolve the title to match, mirroring the original process_record logic.

    Returns (title, uploader, year_hint, media_hint).
    """
    cleaned = clean_source_name(source_name or "")

    title = (cleaned_title or "").strip() or cleaned.title
    resolved_uploader = (uploader or "").strip() or cleaned.uploader

    year_hint = cleaned.year_hint
    if year_hint is None and title:
        year_hint = extract_year_hint(title)

    if title and is_unidentifiable_name(title):
        title = None

    return title, resolved_uploader, year_hint, cleaned.media_hint
