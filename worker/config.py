"""Configuration and secret redaction helpers.

All configuration comes from environment variables so the same code runs
locally and on GitHub Actions. No secret is ever written to disk or logs.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CACHE_SEED = REPO_ROOT / "seed" / "tmdb_cache.jsonl.gz"

# Reasons the worker is allowed to write back to unmatched_shares.
KNOWN_REASONS = (
    "unidentifiable_name",
    "ambiguous_or_low_confidence",
    "tmdb_no_results",
    "tmdb_details_error",
    "tmdb_missing_id",
    "year_mismatch",
    "details_title_mismatch",
)

# Default backlog. The worker never touches other reason categories unless
# explicitly configured via WORKER_REASONS.
DEFAULT_REASONS = ("tmdb_not_identified_no_api_key",)

VALID_MODES = ("run", "dry_run", "pause", "resume", "status")

# Processing scope. "eligible" is the original scheduled-worker behavior.
# "all" scans every row currently in unmatched_shares regardless of reason.
VALID_SCOPES = ("eligible", "all")
DEFAULT_SCOPE = "eligible"
NORMAL_WORKER_NAME = "unmatched_enrichment"
WILDCARD_REASON = "*"
EXECUTION_WORKER_PREFIX = "unmatched_reprocess_all"


def wildcard_reasons(reasons: Optional[Sequence[str]]) -> bool:
    """True when the reason filter asks for every row (migration 002)."""
    return WILDCARD_REASON in tuple(reasons or ())


def reason_matches(reason: Optional[str], reasons: Optional[Sequence[str]]) -> bool:
    """Python mirror of the migration 002 SQL reason predicate.

    The wildcard branch is evaluated first, so rows whose reason is NULL are
    included during an all-scope scan just like every other row.
    """
    return wildcard_reasons(reasons) or reason in tuple(reasons or ())


def execution_worker_name(scope: str, env: Mapping[str, str]) -> str:
    """Return the checkpoint namespace for this execution.

    Normal/eligible executions keep the original shared worker name and
    checkpoint. Every all-scope execution gets its own namespace derived from
    the GitHub Actions run id and attempt, so it always starts at id=0 and
    never inherits a previous full-scan cursor.
    """
    normalized = (scope or DEFAULT_SCOPE).strip().lower()
    if normalized != "all":
        name = (env.get("WORKER_NAME") or NORMAL_WORKER_NAME).strip()
        return name or NORMAL_WORKER_NAME
    run_id = (env.get("GITHUB_RUN_ID") or "local").strip() or "local"
    attempt = (env.get("GITHUB_RUN_ATTEMPT") or "1").strip() or "1"
    return f"{EXECUTION_WORKER_PREFIX}_{run_id}_{attempt}"


_SECRET_PATTERNS = (
    re.compile(r"sb_secret_[A-Za-z0-9_\-]+"),
    re.compile(r"sb_publishable_[A-Za-z0-9_\-]+"),
    re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,}"),
    re.compile(r"(?i)(api_key|apikey|token|authorization|secret)(\s*[=:]\s*)[^&\s,;\"']+"),
)


def mask_secret(value: Optional[str]) -> str:
    """Return a fixed placeholder; never reveal any part of a secret."""
    return "***" if value else "(unset)"


def redact_text(text: Optional[str]) -> str:
    """Best-effort removal of credentials from arbitrary text."""
    if not text:
        return ""
    out = str(text)
    for pattern in _SECRET_PATTERNS:
        out = pattern.sub(lambda m: (m.group(1) + m.group(2) + "***") if m.lastindex == 2 else "***", out)
    return out


def redact_url(url: str) -> str:
    """Strip credential-bearing query parameters from a URL for logging."""
    if not url:
        return ""
    cleaned = re.sub(
        r"(?i)([?&](?:api_key|apikey|token|access_token|key)=)[^&]*",
        r"\1***",
        str(url),
    )
    return redact_text(cleaned)


def _env_int(env: Mapping[str, str], name: str, default: int, minimum: int, maximum: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    return max(minimum, min(maximum, value))


def _env_float(env: Mapping[str, str], name: str, default: float, minimum: float, maximum: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number, got {raw!r}") from exc
    return max(minimum, min(maximum, value))


def _env_bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _env_reasons(env: Mapping[str, str]) -> tuple[str, ...]:
    raw = (env.get("WORKER_REASONS") or "").strip()
    if not raw:
        return DEFAULT_REASONS
    reasons = tuple(part.strip() for part in raw.split(",") if part.strip())
    return reasons or DEFAULT_REASONS


@dataclass(frozen=True)
class Config:
    supabase_url: str
    supabase_key: str
    tmdb_api_key: str
    worker_name: str = "unmatched_enrichment"
    batch_size: int = 100
    max_batches: int = 10
    max_records: int = 1000
    mode: str = "run"
    scope: str = DEFAULT_SCOPE
    confirm_all_run: bool = False
    reasons: tuple[str, ...] = DEFAULT_REASONS
    request_timeout: float = 20.0
    max_retries: int = 4
    backoff_base: float = 1.0
    backoff_max: float = 30.0
    tmdb_min_interval: float = 0.26
    cache_seed_path: Optional[Path] = DEFAULT_CACHE_SEED
    use_supabase_cache: bool = True
    failure_max_attempts: int = 5
    log_level: str = "INFO"
    input_file: Optional[Path] = None
    dry_run_sample: int = 20
    request_jitter: bool = True

    def __post_init__(self) -> None:
        # The all scope is defined by the wildcard reason, regardless of any
        # WORKER_REASONS value inherited from the normal worker environment.
        if self.scope == "all":
            object.__setattr__(self, "reasons", (WILDCARD_REASON,))

    @property
    def dry_run(self) -> bool:
        return self.mode == "dry_run"

    @property
    def all_scope(self) -> bool:
        return self.scope == "all"

    @property
    def use_failure_ledger(self) -> bool:
        """All-scope scans unmatched_shares directly and never touches the ledger."""
        return not self.all_scope

    def validate(self) -> None:
        if self.mode not in VALID_MODES:
            raise ValueError(f"mode must be one of {VALID_MODES}, got {self.mode!r}")
        if self.scope not in VALID_SCOPES:
            raise ValueError(f"scope must be one of {VALID_SCOPES}, got {self.scope!r}")
        if self.all_scope and self.mode in {"pause", "resume"}:
            # Every all-scope execution has its own checkpoint namespace, so
            # there is no shared state for pause/resume to act on across runs.
            raise ValueError(
                "mode=pause and mode=resume are not supported with scope=all: "
                "each all-scope execution uses a unique checkpoint namespace, "
                "so it cannot be paused or resumed across separate dispatches. "
                "Use scope=eligible for pause/resume, or dispatch a new "
                "scope=all execution (which starts a fresh full scan)."
            )
        if self.all_scope and self.mode == "run" and not self.confirm_all_run:
            # Defense in depth: the Actions workflow also checks this before
            # starting the worker. Keep the code check so a direct/local run
            # cannot accidentally write with scope=all.
            raise ValueError(
                "scope=all with mode=run requires CONFIRM_ALL_RUN=true; "
                "run mode=dry_run first, then explicitly confirm the real run"
            )
        if not self.supabase_url.startswith(("https://", "http://")):
            raise ValueError("SUPABASE_URL must start with https:// or http://")
        if not self.supabase_key:
            raise ValueError("SUPABASE_SECRET_KEY is required")
        if not self.tmdb_api_key:
            raise ValueError("TMDB_API_KEY is required")
        if self.batch_size < 1 or self.batch_size > 500:
            raise ValueError("batch_size must be between 1 and 500")
        if self.max_batches < 1:
            raise ValueError("max_batches must be >= 1")
        if self.max_records < 1:
            raise ValueError("max_records must be >= 1")
        if not self.reasons:
            raise ValueError("at least one reason must be configured")
        if self.input_file is not None and not self.input_file.exists():
            raise ValueError(f"INPUT_FILE does not exist: {self.input_file}")

    def public_dict(self) -> dict:
        """Safe representation for logs (no secrets)."""
        return {
            "worker_name": self.worker_name,
            "batch_size": self.batch_size,
            "max_batches": self.max_batches,
            "max_records": self.max_records,
            "mode": self.mode,
            "scope": self.scope,
            "confirm_all_run": self.confirm_all_run,
            "reasons": list(self.reasons),
            "request_timeout": self.request_timeout,
            "max_retries": self.max_retries,
            "tmdb_min_interval": self.tmdb_min_interval,
            "cache_seed": str(self.cache_seed_path) if self.cache_seed_path else None,
            "use_supabase_cache": self.use_supabase_cache,
            "failure_max_attempts": self.failure_max_attempts,
            "input_file": str(self.input_file) if self.input_file else None,
            "supabase_url": redact_url(self.supabase_url),
            "supabase_key": mask_secret(self.supabase_key),
            "tmdb_api_key": mask_secret(self.tmdb_api_key),
        }

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Config":
        env = os.environ if env is None else env

        mode = (env.get("MODE") or "run").strip().lower()
        if _env_bool(env, "DRY_RUN"):
            mode = "dry_run"

        scope = (env.get("SCOPE") or DEFAULT_SCOPE).strip().lower()
        worker_name = execution_worker_name(scope, env)

        seed_raw = (env.get("CACHE_SEED_PATH") or "").strip()
        seed_path: Optional[Path] = Path(seed_raw) if seed_raw else DEFAULT_CACHE_SEED
        if seed_path is not None and not seed_path.exists():
            seed_path = None

        input_raw = (env.get("INPUT_FILE") or "").strip()

        return cls(
            supabase_url=(env.get("SUPABASE_URL") or "").strip().rstrip("/"),
            supabase_key=(env.get("SUPABASE_SECRET_KEY") or "").strip(),
            tmdb_api_key=(env.get("TMDB_API_KEY") or "").strip(),
            worker_name=worker_name,
            batch_size=_env_int(env, "BATCH_SIZE", 100, 1, 500),
            max_batches=_env_int(env, "MAX_BATCHES", 10, 1, 1000),
            max_records=_env_int(env, "MAX_RECORDS", 1000, 1, 100000),
            mode=mode,
            scope=scope,
            confirm_all_run=_env_bool(env, "CONFIRM_ALL_RUN", False),
            reasons=(WILDCARD_REASON,) if scope == "all" else _env_reasons(env),
            request_timeout=_env_float(env, "REQUEST_TIMEOUT", 20.0, 1.0, 120.0),
            max_retries=_env_int(env, "MAX_RETRIES", 4, 0, 10),
            backoff_base=_env_float(env, "BACKOFF_BASE", 1.0, 0.1, 10.0),
            backoff_max=_env_float(env, "BACKOFF_MAX", 30.0, 1.0, 120.0),
            tmdb_min_interval=_env_float(env, "TMDB_MIN_INTERVAL", 0.26, 0.0, 2.0),
            cache_seed_path=seed_path,
            use_supabase_cache=_env_bool(env, "USE_SUPABASE_CACHE", True),
            failure_max_attempts=_env_int(env, "FAILURE_MAX_ATTEMPTS", 5, 1, 20),
            log_level=(env.get("LOG_LEVEL") or "INFO").strip().upper(),
            input_file=Path(input_raw) if input_raw else None,
            dry_run_sample=_env_int(env, "DRY_RUN_SAMPLE", 20, 0, 200),
            request_jitter=_env_bool(env, "REQUEST_JITTER", True),
        )
