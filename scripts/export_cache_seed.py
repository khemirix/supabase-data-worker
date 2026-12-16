"""Export the original SQLite TMDB cache to a gzipped JSONL seed.

Usage:
    python scripts/export_cache_seed.py <path-to-tmdb_cache.sqlite3> [output.gz]

The seed contains only public TMDB payloads. The API key is never part of
the cache key (the original client excluded it), and this script refuses to
write a seed if any key looks like it contains a credential.
"""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
import sys
from pathlib import Path

CREDENTIAL_RE = re.compile(r"(?i)(api_key|apikey|authorization|bearer|sb_secret_|eyJ[A-Za-z0-9_-]{10,}\.)")


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2

    source = Path(sys.argv[1])
    output = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(__file__).resolve().parent.parent / "seed" / "tmdb_cache.jsonl.gz"

    if not source.exists():
        print(f"source not found: {source}")
        return 2

    connection = sqlite3.connect(source)
    try:
        rows = connection.execute("select cache_key, payload from tmdb_cache").fetchall()
    finally:
        connection.close()

    output.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with gzip.open(output, "wt", encoding="utf-8", compresslevel=9) as handle:
        for key, payload in rows:
            if not key or payload is None:
                continue
            if CREDENTIAL_RE.search(str(key)):
                raise SystemExit(f"refusing to export credential-like cache key: {key[:60]}")
            try:
                parsed = json.loads(payload)
            except (TypeError, ValueError):
                continue
            handle.write(json.dumps({"k": key, "p": parsed}, ensure_ascii=False) + "\n")
            written += 1

    print(json.dumps({"rows_in_source": len(rows), "rows_written": written, "output": str(output), "bytes": output.stat().st_size}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
