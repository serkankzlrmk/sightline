"""scripts/daily_ingest.py --purge-only (the scheduler's standalone purge step)."""

import sys

import pytest


@pytest.fixture()
def ingest_module():
    import scripts.daily_ingest as di

    return di


def test_purge_only_runs_purge_with_defaults(ingest_module, monkeypatch):
    calls = {}

    def fake_purge(days, dry_run):
        calls["args"] = (days, dry_run)
        return {"reports_purged": 7, "chunks_purged_chroma": 3}

    checkpoints = []
    monkeypatch.setattr(ingest_module, "purge_old_data", fake_purge)
    monkeypatch.setattr(ingest_module, "wal_checkpoint", lambda path="": checkpoints.append(path) or True)
    monkeypatch.setattr(sys, "argv", ["daily_ingest.py", "--purge-only"])

    assert ingest_module.main() == 0
    assert calls["args"] == (180, False)  # default 180-day (6-month) threshold, real run
    assert len(checkpoints) == 1  # WAL checkpoint runs after the purge


def test_purge_only_respects_dry_run_and_purge_days(ingest_module, monkeypatch):
    calls = {}
    monkeypatch.setattr(
        ingest_module,
        "purge_old_data",
        lambda days, dry_run: (
            calls.update(days=days, dry_run=dry_run) or {"reports_purged": 0, "chunks_purged_chroma": 0}
        ),
    )
    monkeypatch.setattr(ingest_module, "wal_checkpoint", lambda path="": True)
    monkeypatch.setattr(sys, "argv", ["daily_ingest.py", "--purge-only", "--dry-run", "--purge-days", "30"])

    assert ingest_module.main() == 0
    assert calls == {"days": 30, "dry_run": True}


def test_purge_only_reports_failure_as_exit_code(ingest_module, monkeypatch):
    def boom(days, dry_run):
        raise RuntimeError("purge exploded")

    monkeypatch.setattr(ingest_module, "purge_old_data", boom)
    monkeypatch.setattr(sys, "argv", ["daily_ingest.py", "--purge-only"])

    assert ingest_module.main() == 1
