"""Persistent checkpoint and run statistics.

The cursor is the highest unmatched_shares.id whose batch was committed.
It only moves forward. Per-record failures are tracked separately in the
worker_failures ledger so a single bad record cannot block the queue.
"""

from __future__ import annotations

import secrets
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from .database_writer import DatabaseWriter


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"run_{stamp}_{secrets.token_hex(3)}"


@dataclass
class WorkerState:
    worker_name: str
    cursor_id: int = 0
    status: str = "idle"
    stats: Dict[str, Any] = field(default_factory=dict)
    last_run_id: Optional[str] = None
    updated_at: Optional[str] = None

    @classmethod
    def from_dict(cls, worker_name: str, data: Optional[Dict[str, Any]]) -> "WorkerState":
        data = data or {}
        try:
            cursor = int(data.get("cursor_id") or 0)
        except (TypeError, ValueError):
            cursor = 0
        return cls(
            worker_name=str(data.get("worker_name") or worker_name),
            cursor_id=max(0, cursor),
            status=str(data.get("status") or "idle"),
            stats=data.get("stats") if isinstance(data.get("stats"), dict) else {},
            last_run_id=data.get("last_run_id"),
            updated_at=data.get("updated_at"),
        )


def state_for_execution(scope: str, worker_name: str, loaded: WorkerState) -> WorkerState:
    """Resolve the starting state for this execution.

    An all-scope execution is a fresh full scan: it ignores any loaded cursor
    and starts at id=0 in its own checkpoint namespace. Eligible executions
    keep the original resume-from-checkpoint behavior.
    """
    if (scope or "").strip().lower() == "all":
        return WorkerState(worker_name=worker_name, cursor_id=0, status="idle")
    return loaded


@dataclass
class CheckpointStore:
    writer: DatabaseWriter
    worker_name: str

    def load(self) -> WorkerState:
        return WorkerState.from_dict(self.worker_name, self.writer.get_state(self.worker_name))

    def save(
        self,
        cursor_id: int,
        status: str,
        stats: Dict[str, Any],
        run_id: Optional[str],
    ) -> WorkerState:
        result = self.writer.set_state(self.worker_name, cursor_id, status, stats, run_id)
        return WorkerState.from_dict(self.worker_name, result)


@dataclass
class RunStats:
    run_id: str = field(default_factory=new_run_id)
    started_at: str = field(default_factory=utc_now_iso)
    completed_at: Optional[str] = None
    mode: str = "run"
    records_discovered: int = 0
    records_processed: int = 0
    movies_matched: int = 0
    tv_matched: int = 0
    left_unmatched: int = 0
    duplicates_detected: int = 0
    invalid_records: int = 0
    temporary_failures: int = 0
    permanent_failures: int = 0
    write_successes: int = 0
    write_failures: int = 0
    already_moved: int = 0
    not_found: int = 0
    would_move: int = 0
    would_keep: int = 0
    batches: int = 0
    failure_retries: int = 0
    checkpoint_position: int = 0
    next_execution_recommendation: str = ""
    reason_counts: Dict[str, int] = field(default_factory=dict)
    cache: Dict[str, int] = field(default_factory=dict)
    errors_sample: list = field(default_factory=list)
    dry_run_sample: list = field(default_factory=list)

    def count_reason(self, reason: str) -> None:
        self.reason_counts[reason] = self.reason_counts.get(reason, 0) + 1

    def sample_error(self, share_key: str, error: str, limit: int = 20) -> None:
        if len(self.errors_sample) < limit:
            self.errors_sample.append({"share_key": share_key, "error": error[:300]})

    def finish(self) -> None:
        self.completed_at = utc_now_iso()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)
