"""TMDB cache: repository seed + optional Supabase-backed persistent cache.

The seed is exported from the original SQLite cache and contains only public
TMDB payloads (no credentials). It is loaded once at startup.

The optional remote cache is accessed through SECURITY DEFINER RPCs in
batches: one read per batch (prefetch) and one write per batch (flush).
"""

from __future__ import annotations

import gzip
import json
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional


class TmdbCache:
    def __init__(
        self,
        seed_path: Optional[Path] = None,
        remote: Any = None,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.seed_path = seed_path
        self.remote = remote
        self.logger = logger or logging.getLogger("worker.cache")
        self._memory: Dict[str, Any] = {}
        self._pending: Dict[str, Any] = {}
        self._remote_loaded = False
        self.seed_size = 0

        if seed_path is not None:
            self._load_seed(seed_path)

    def _load_seed(self, path: Path) -> None:
        if not path.exists():
            self.logger.warning("cache_seed_missing", extra={"event": "cache_seed_missing", "path": str(path)})
            return
        try:
            with gzip.open(path, "rt", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    item = json.loads(line)
                    key = item.get("k")
                    payload = item.get("p")
                    if key and payload is not None:
                        self._memory[key] = payload
            self.seed_size = len(self._memory)
            self.logger.info("cache_seed_loaded", extra={"event": "cache_seed_loaded", "entries": self.seed_size})
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            self.logger.warning("cache_seed_invalid", extra={"event": "cache_seed_invalid", "error": type(exc).__name__})

    def get(self, key: str) -> Any:
        if key in self._memory:
            return self._memory[key]
        return None

    def put(self, key: str, payload: Any) -> None:
        self._memory[key] = payload
        if self.remote is not None:
            self._pending[key] = payload

    def prefetch(self, keys: Iterable[str]) -> None:
        """Load remote cache entries for keys not already in memory."""
        if self.remote is None:
            return
        missing = [key for key in dict.fromkeys(keys) if key not in self._memory]
        if not missing:
            return
        try:
            found = self.remote.cache_get(missing) or {}
        except Exception as exc:  # cache is best-effort
            self.logger.warning(
                "cache_prefetch_failed",
                extra={"event": "cache_prefetch_failed", "error": type(exc).__name__, "count": len(missing)},
            )
            return
        for key, payload in found.items():
            self._memory[key] = payload
        self._remote_loaded = True

    def flush(self) -> int:
        """Persist buffered entries in one remote call. Returns entry count."""
        if self.remote is None or not self._pending:
            return 0
        entries = [{"key": key, "payload": payload} for key, payload in self._pending.items()]
        try:
            self.remote.cache_put(entries)
        except Exception as exc:  # cache is best-effort
            self.logger.warning(
                "cache_flush_failed",
                extra={"event": "cache_flush_failed", "error": type(exc).__name__, "count": len(entries)},
            )
            return 0
        count = len(self._pending)
        self._pending.clear()
        return count

    def stats(self) -> Dict[str, int]:
        return {"seed_entries": self.seed_size, "memory_entries": len(self._memory), "pending_writes": len(self._pending)}
