"""Tests for scripts/backup_status.py."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import backup_status


def _manifest(tmp_path: Path, *, status: str = "ok", age_hours: float = 1.0, offsite: str = "ok") -> Path:
    finished = datetime.now(UTC) - timedelta(hours=age_hours)
    payload = {
        "schema": 1,
        "run_id": "20261206T030000Z",
        "started_at": (finished - timedelta(minutes=4)).isoformat(timespec="seconds"),
        "finished_at": finished.isoformat(timespec="seconds"),
        "status": status,
        "offsite": {"status": offsite, "reason": ""},
        "failures": [{"store": "obs", "stage": "backup", "error": "missing"}],
    }
    path = tmp_path / "latest.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_fresh_ok_manifest_passes(tmp_path: Path) -> None:
    path = _manifest(tmp_path, status="ok", age_hours=2)
    assert backup_status.main(["--manifest", str(path)]) == 0


def test_warn_manifest_passes(tmp_path: Path) -> None:
    path = _manifest(tmp_path, status="warn", age_hours=2)
    assert backup_status.main(["--manifest", str(path)]) == 0


def test_stale_manifest_fails(tmp_path: Path) -> None:
    path = _manifest(tmp_path, age_hours=30)
    assert backup_status.main(["--manifest", str(path)]) == 1


def test_failed_manifest_fails(tmp_path: Path) -> None:
    path = _manifest(tmp_path, status="failed", age_hours=1)
    assert backup_status.main(["--manifest", str(path)]) == 1


def test_missing_manifest_fails(tmp_path: Path) -> None:
    assert backup_status.main(["--manifest", str(tmp_path / "missing.json")]) == 1


def test_offsite_failure_fails(tmp_path: Path) -> None:
    path = _manifest(tmp_path, status="ok", age_hours=1, offsite="failed")
    assert backup_status.main(["--manifest", str(path)]) == 1


def test_malformed_manifest_fails(tmp_path: Path) -> None:
    path = tmp_path / "latest.json"
    path.write_text("{not-json", encoding="utf-8")
    assert backup_status.main(["--manifest", str(path)]) == 1


def test_json_output_is_machine_readable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = _manifest(tmp_path, status="ok", age_hours=1)
    assert backup_status.main(["--manifest", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["run_id"] == "20261206T030000Z"
    assert payload["age_hours"] == pytest.approx(1.0, abs=0.1)


def test_non_object_manifest_fails(tmp_path: Path) -> None:
    path = tmp_path / "latest.json"
    path.write_text("[]", encoding="utf-8")
    assert backup_status.main(["--manifest", str(path)]) == 1


def test_very_old_offsite_last_success_does_not_fail_status(tmp_path: Path) -> None:
    """offsite_state age is alerting's job; the deploy status gate still passes on a fresh run."""
    path = _manifest(tmp_path, status="ok", age_hours=2)
    payload = json.loads(path.read_text(encoding="utf-8"))
    old = (datetime.now(UTC) - timedelta(days=400)).isoformat(timespec="seconds")
    payload["offsite_state"] = {
        "enabled": True,
        "since": old,
        "last_success": {"run_id": "20251101T030000Z", "finished_at": old},
    }
    payload["offsite"] = {"status": "skipped", "reason": "not attempted", "objects": [], "bytes_uploaded": 0}
    path.write_text(json.dumps(payload), encoding="utf-8")
    assert backup_status.main(["--manifest", str(path)]) == 0
