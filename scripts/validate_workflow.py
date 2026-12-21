"""Validate the GitHub Actions workflow structure.

Usage: python scripts/validate_workflow.py [path]
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml


def main() -> int:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(".github/workflows/worker.yml")
    with path.open("r", encoding="utf-8") as handle:
        doc = yaml.safe_load(handle)

    triggers = doc.get("on", doc.get(True))
    assert triggers is not None, "missing 'on:' section"
    assert "workflow_dispatch" in triggers, "missing workflow_dispatch"
    assert "schedule" in triggers, "missing schedule"
    assert triggers["schedule"][0]["cron"] == "7,22,37,52 * * * *", "unexpected cron"

    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {
        "scope",
        "mode",
        "confirm_all_run",
        "batch_size",
        "max_batches",
        "max_records",
    }, inputs
    assert inputs["scope"]["default"] == "eligible"
    assert set(inputs["scope"]["options"]) == {"eligible", "all"}
    assert inputs["mode"]["default"] == "run"
    assert inputs["confirm_all_run"]["type"] == "boolean"
    assert inputs["confirm_all_run"]["default"] is False
    assert "authorize database writes" in inputs["confirm_all_run"]["description"]

    env = doc["jobs"]["worker"]["env"]
    assert "SCOPE" in env, "missing SCOPE env"
    assert "schedule" in str(env["SCOPE"]) and "eligible" in str(env["SCOPE"]), (
        "the schedule must be forced to the eligible scope"
    )
    assert "CONFIRM_ALL_RUN" in env, "missing CONFIRM_ALL_RUN env"
    assert "confirm_all_run" in str(env["CONFIRM_ALL_RUN"]), "confirmation must be wired to the input"

    assert doc["concurrency"]["group"] == "supabase-data-worker"
    assert doc["concurrency"]["cancel-in-progress"] is False
    assert doc["permissions"]["contents"] == "read"

    job = doc["jobs"]["worker"]
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 30

    env = job["env"]
    expected = {
        "SUPABASE_URL": "secrets.SUPABASE_URL",
        "SUPABASE_SECRET_KEY": "secrets.SUPABASE_SECRET_KEY",
        "TMDB_API_KEY": "secrets.TMDB_API_KEY",
    }
    for name, secret_ref in expected.items():
        assert name in env, f"missing env {name}"
        assert secret_ref in env[name], f"{name} must come from {secret_ref}"

    step_names = [step.get("name") for step in job["steps"]]
    for required in (
        "Checkout",
        "Set up Python",
        "Offline tests",
        "Verify all-scope authorization",
        "Run worker",
    ):
        assert required in step_names, f"missing step: {required}"

    verify_index = step_names.index("Verify all-scope authorization")
    assert verify_index < step_names.index("Run worker"), (
        "authorization must be checked before the worker starts"
    )
    verify_script = job["steps"][verify_index]["run"]
    for required in ("SCOPE", "all", "MODE", "run", "CONFIRM_ALL_RUN", "exit 1"):
        assert required in verify_script, f"authorization step misses {required}"

    print(
        json.dumps(
            {
                "yaml": "valid",
                "triggers": sorted(triggers.keys()),
                "inputs": sorted(inputs.keys()),
                "cron": triggers["schedule"][0]["cron"],
                "timeout_minutes": job["timeout-minutes"],
                "concurrency": doc["concurrency"]["group"],
                "secrets": sorted(expected),
                "steps": step_names,
            }
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
