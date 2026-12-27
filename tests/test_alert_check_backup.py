"""Tests for the nightly-backup alert rule (A03 remediation, design §5).

No network: every test writes a local manifest fixture, drives the helper
directly, or monkeypatches delivery. Manifest paths point at temporary
directories and the fixtures contain no production data or secrets.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

MAX_AGE_HOURS = 26.0


def _iso(hours_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat(timespec="seconds")


def _ok_stores() -> dict:
    return {
        "reliefweb": {
            "artifact": "reliefweb_20261206_0300.db",
            "status": "ok",
            "required": True,
            "bytes": 615575552,
            "sha256": "0" * 64,
            "integrity": "ok",
            "rows": {"reports": 4830, "chunks": 232123},
        },
        "chats": {"artifact": "chats_20261206_0300.db", "status": "ok", "required": True},
    }


def _write_manifest(
    path: Path,
    *,
    status: str = "ok",
    age_hours: float = 2.0,
    stores: dict | None = None,
    files: dict | None = None,
    failures: list | None = None,
    offsite: str = "ok",
    include_finished_at: bool = True,
    include_started_at: bool = True,
) -> Path:
    """Write a manifest shaped like scripts/backup_run.py's output."""
    manifest: dict = {
        "schema": 1,
        "run_id": "20261206T030001Z",
        "started_at": _iso(age_hours + 0.1),
        "status": status,
        "host": "backup-host",
        "release": "test-release",
        "backup_dir": str(path.parent),
        "disk": {"free_bytes_before": 1, "free_bytes_after": 1, "min_free_bytes": 1},
        "stores": stores if stores is not None else _ok_stores(),
        "directories": {},
        "files": files if files is not None else {},
        "retention": {"deleted": [], "kept": {}, "errors": []},
        "offsite": {"status": offsite, "reason": "", "objects": [], "bytes_uploaded": 0},
        "failures": failures or [],
    }
    if include_finished_at:
        manifest["finished_at"] = _iso(age_hours)
    if not include_started_at:
        manifest.pop("started_at")
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


# ── scripts/alert_check.py::check_backup ────────────────────────────────────


def test_missing_manifest_alerts(tmp_path):
    from scripts.alert_check import check_backup

    alert = check_backup(str(tmp_path / "latest.json"), MAX_AGE_HOURS)

    assert alert is not None
    assert alert["key"] == "backup"
    assert alert["severity"] == "critical"
    assert "missing" in alert["title"].lower()
    assert "no backup manifest" in alert["detail"]


def test_stale_manifest_alerts_with_age(tmp_path):
    from scripts.alert_check import check_backup

    manifest = _write_manifest(tmp_path / "latest.json", age_hours=30.0)
    alert = check_backup(str(manifest), MAX_AGE_HOURS)

    assert alert is not None
    assert alert["title"] == "Nightly backup stale"
    assert "age 30.0 h" in alert["detail"]
    assert "exceeds" in alert["detail"]


def test_failed_manifest_lists_failed_store(tmp_path):
    from scripts.alert_check import check_backup

    stores = _ok_stores()
    stores["reliefweb"]["status"] = "failed"
    stores["reliefweb"]["error"] = "disk full"
    manifest = _write_manifest(
        tmp_path / "latest.json",
        status="failed",
        stores=stores,
        files={"firebase_sa": {"artifact": "firebase_sa_20261206_0300", "status": "skipped", "required": False}},
        failures=[
            {"store": "reliefweb", "stage": "backup", "error": "disk full"},
            {"store": "firebase_sa", "stage": "backup", "error": "source missing"},
        ],
    )
    alert = check_backup(str(manifest), MAX_AGE_HOURS)

    assert alert is not None
    assert alert["title"] == "Nightly backup failed"
    assert "failed stores: reliefweb" in alert["detail"]
    # Optional artifacts that were merely skipped are not "failed stores".
    assert "firebase_sa" not in alert["detail"]
    assert "status=failed" in alert["detail"]


def test_required_store_missing_marks_manifest_failed(tmp_path):
    from scripts.alert_check import check_backup

    stores = _ok_stores()
    stores["chats"] = {"artifact": "chats_20261206_0300.db", "status": "skipped", "required": True}
    manifest = _write_manifest(tmp_path / "latest.json", status="failed", stores=stores)
    alert = check_backup(str(manifest), MAX_AGE_HOURS)

    assert alert is not None
    assert "chats" in alert["detail"]


def test_fresh_ok_manifest_has_no_alert(tmp_path):
    from scripts.alert_check import check_backup

    manifest = _write_manifest(tmp_path / "latest.json", age_hours=2.0)
    assert check_backup(str(manifest), MAX_AGE_HOURS) is None


def test_warn_manifest_has_no_alert(tmp_path):
    from scripts.alert_check import check_backup

    manifest = _write_manifest(tmp_path / "latest.json", status="warn", age_hours=2.0)
    assert check_backup(str(manifest), MAX_AGE_HOURS) is None


def test_malformed_json_does_not_crash(tmp_path):
    from scripts.alert_check import check_backup

    manifest = tmp_path / "latest.json"
    manifest.write_text("{not valid json", encoding="utf-8")
    alert = check_backup(str(manifest), MAX_AGE_HOURS)

    assert alert is not None
    assert "unreadable" in alert["title"].lower()
    assert "not valid JSON" in alert["detail"]


def test_unreadable_manifest_does_not_crash(tmp_path):
    from scripts.alert_check import check_backup

    manifest = tmp_path / "latest.json"
    manifest.mkdir()
    alert = check_backup(str(manifest), MAX_AGE_HOURS)

    assert alert is not None
    assert "unreadable" in alert["title"].lower()


def test_manifest_without_timestamps_alerts_age_unknown(tmp_path):
    from scripts.alert_check import check_backup

    manifest = _write_manifest(
        tmp_path / "latest.json",
        age_hours=2.0,
        include_finished_at=False,
        include_started_at=False,
    )
    alert = check_backup(str(manifest), MAX_AGE_HOURS)

    assert alert is not None
    assert alert["title"] == "Nightly backup age unknown"
    assert "age unknown" in alert["detail"]


def test_failed_offsite_upload_alerts(tmp_path):
    from scripts.alert_check import check_backup

    manifest = _write_manifest(tmp_path / "latest.json", age_hours=2.0, offsite="failed")
    alert = check_backup(str(manifest), MAX_AGE_HOURS)

    assert alert is not None
    assert alert["severity"] == "warning"
    assert alert["title"] == "Offsite backup upload failed"
    assert "offsite=failed" in alert["detail"]


def test_not_configured_offsite_does_not_alert(tmp_path):
    from scripts.alert_check import check_backup

    manifest = _write_manifest(tmp_path / "latest.json", status="warn", age_hours=2.0, offsite="not_configured")
    assert check_backup(str(manifest), MAX_AGE_HOURS) is None


# ── settings + existing alert path ──────────────────────────────────────────


def test_backup_settings_prefer_config_then_env(monkeypatch, tmp_path):
    import config
    from scripts import alert_check as ac

    monkeypatch.setattr(config, "BACKUP_MANIFEST_PATH", str(tmp_path / "config.json"), raising=False)
    monkeypatch.setattr(config, "ALERT_BACKUP_MAX_AGE_HOURS", 12, raising=False)
    assert ac.backup_manifest_path() == str(tmp_path / "config.json")
    assert ac.backup_max_age_hours() == 12.0

    monkeypatch.setattr(config, "BACKUP_MANIFEST_PATH", "", raising=False)
    monkeypatch.setenv("BACKUP_MANIFEST_PATH", str(tmp_path / "env.json"))
    assert ac.backup_manifest_path() == str(tmp_path / "env.json")


def test_evaluate_thresholds_unchanged_by_backup_rule():
    from scripts.alert_check import evaluate

    alerts = evaluate(
        {"requests": 100, "error_rate": 0.05, "tool_calls": 100, "tool_error_rate": 0.2},
        {"checked": False},
        min_requests=20,
        error_rate=0.02,
        tool_rate=0.10,
    )
    assert {a["key"] for a in alerts} == {"5xx_rate", "tool_error_rate"}


@pytest.fixture(autouse=True)
def _stub_source_freshness(monkeypatch):
    import datasources.freshness as freshness

    monkeypatch.setattr(
        freshness,
        "source_freshness",
        lambda **kw: {"generated_at": "", "sources": [], "unavailable_stores": []},
    )


@pytest.fixture()
def alert_env(tmp_path, monkeypatch):
    import config
    from observability import error_tracking

    settings = {
        "ERRORS_DB_PATH": tmp_path / "errors.db",
        "ERRORS_ENABLED": True,
        "ERRORS_SALT": "test-salt",
        "ALERT_WEBHOOK_URL": "",
        "ALERT_TELEGRAM_BOT_TOKEN": "",
        "ALERT_TELEGRAM_CHAT_ID": "",
        "ALERT_MIN_REQUESTS": 5,
        "ALERT_5XX_RATE": 0.02,
        "ALERT_TOOL_ERROR_RATE": 0.10,
        "ALERT_COOLDOWN_MIN": 30,
        "ALERT_DAILY_COST_USD": 0.0,
        "ALERT_USER_DAILY_COST_USD": 0.0,
        "BACKUP_MANIFEST_PATH": str(tmp_path / "latest.json"),
        "ALERT_BACKUP_MAX_AGE_HOURS": MAX_AGE_HOURS,
    }
    for name, value in settings.items():
        monkeypatch.setattr(config, name, value, raising=False)
    error_tracking.reset_for_tests()
    yield
    error_tracking.reset_for_tests()


def _patch_alert_inputs(monkeypatch):
    import scripts.alert_check as ac

    monkeypatch.setattr(
        ac,
        "collect_metrics",
        lambda minutes=15: {
            "window_minutes": 15,
            "requests": 100,
            "errors": 10,
            "error_rate": 0.1,
            "tool_calls": 0,
            "tool_errors": 0,
            "tool_error_rate": 0.0,
        },
    )
    monkeypatch.setattr(ac, "check_health", lambda url: {"checked": False})


def test_run_appends_backup_alert_alongside_existing(alert_env, monkeypatch):
    import scripts.alert_check as ac

    _patch_alert_inputs(monkeypatch)
    backup_alert = {"key": "backup", "severity": "critical", "title": "test", "detail": "test detail"}
    monkeypatch.setattr(ac, "check_backup", lambda path, age: backup_alert)

    report = ac.run(dry_run=True)

    assert {alert["key"] for alert in report["alerts"]} == {"5xx_rate", "backup"}
    assert report["backup"] == backup_alert
    assert report["delivery"]["skipped"] is True


def test_run_keeps_existing_alerts_when_backup_is_healthy(alert_env, monkeypatch):
    import scripts.alert_check as ac

    _patch_alert_inputs(monkeypatch)
    monkeypatch.setattr(ac, "check_backup", lambda path, age: None)

    report = ac.run(dry_run=True)

    assert {alert["key"] for alert in report["alerts"]} == {"5xx_rate"}
    assert report["backup"] is None


def test_run_crashed_backup_check_does_not_break_alerting(alert_env, monkeypatch):
    import scripts.alert_check as ac

    _patch_alert_inputs(monkeypatch)

    def boom(path, age):
        raise RuntimeError("manifest exploded")

    monkeypatch.setattr(ac, "check_backup", boom)
    report = ac.run(dry_run=True)

    assert {"5xx_rate", "backup"} <= {alert["key"] for alert in report["alerts"]}
    assert report["backup"]["title"] == "Backup check error"


# ── scripts/post_deploy_verify.py::check_backup ─────────────────────────────


def test_post_deploy_missing_manifest_is_skipped_by_default(tmp_path):
    from scripts.post_deploy_verify import check_backup

    checks = check_backup(str(tmp_path / "latest.json"), MAX_AGE_HOURS)

    assert len(checks) == 1
    assert checks[0]["name"] == "backup:manifest"
    assert checks[0]["skipped"] is True
    assert checks[0]["blocking"] is False
    assert "backup manifest unavailable" in checks[0]["detail"]


def test_post_deploy_strict_mode_requires_manifest(tmp_path):
    from scripts.post_deploy_verify import check_backup

    checks = check_backup(str(tmp_path / "latest.json"), MAX_AGE_HOURS, require_manifest=True)

    assert checks[0]["skipped"] is False
    assert checks[0]["blocking"] is True
    assert checks[0]["ok"] is False


def test_post_deploy_stale_manifest_blocks_and_flag_downgrades(tmp_path):
    from scripts.post_deploy_verify import check_backup

    manifest = _write_manifest(tmp_path / "latest.json", age_hours=30.0)
    blocked = check_backup(str(manifest), MAX_AGE_HOURS)
    assert blocked[0]["ok"] is False
    assert blocked[0]["blocking"] is True

    allowed = check_backup(str(manifest), MAX_AGE_HOURS, allow_stale=True)
    assert allowed[0]["ok"] is False
    assert allowed[0]["blocking"] is False
    assert "allowed" in allowed[0]["detail"]


def test_post_deploy_failed_manifest_blocks_even_with_allow_stale(tmp_path):
    from scripts.post_deploy_verify import check_backup

    stores = _ok_stores()
    stores["reliefweb"]["status"] = "failed"
    manifest = _write_manifest(tmp_path / "latest.json", status="failed", stores=stores)
    checks = check_backup(str(manifest), MAX_AGE_HOURS, allow_stale=True)

    assert checks[0]["ok"] is False
    assert checks[0]["blocking"] is True


def test_post_deploy_fresh_manifest_and_corpus_artifact_pass(tmp_path, monkeypatch):
    import scripts.post_deploy_verify as pdv

    artifact = tmp_path / "reliefweb_20261206_0300.db"
    artifact.write_bytes(b"x")
    manifest = _write_manifest(tmp_path / "latest.json", age_hours=2.0)
    monkeypatch.setattr(pdv, "MIN_CORPUS_ARTIFACT_BYTES", 1)

    checks = pdv.check_backup(str(manifest), MAX_AGE_HOURS)

    assert [entry["name"] for entry in checks] == ["backup:manifest", "backup:corpus"]
    assert all(entry["ok"] for entry in checks)
    assert all(not entry["skipped"] for entry in checks)


def test_post_deploy_age_gzipped_corpus_artifact_passes(tmp_path, monkeypatch):
    import scripts.post_deploy_verify as pdv

    # The backup job gzips old DB artifacts in place; the manifest keeps the .db name.
    artifact = tmp_path / "reliefweb_20261206_0300.db.gz"
    artifact.write_bytes(b"x")
    manifest = _write_manifest(tmp_path / "latest.json", age_hours=2.0)
    monkeypatch.setattr(pdv, "MIN_CORPUS_ARTIFACT_BYTES", 1)

    checks = pdv.check_backup(str(manifest), MAX_AGE_HOURS)

    corpus = next(entry for entry in checks if entry["name"] == "backup:corpus")
    assert corpus["ok"] is True
    assert corpus["detail"].endswith(".db.gz: 0.0 MiB (minimum 0 MiB)")


def test_post_deploy_small_corpus_artifact_blocks(tmp_path, monkeypatch):
    import scripts.post_deploy_verify as pdv

    artifact = tmp_path / "reliefweb_20261206_0300.db"
    artifact.write_bytes(b"x")
    manifest = _write_manifest(tmp_path / "latest.json", age_hours=2.0)
    monkeypatch.setattr(pdv, "MIN_CORPUS_ARTIFACT_BYTES", 1024)

    checks = pdv.check_backup(str(manifest), MAX_AGE_HOURS)

    corpus = next(entry for entry in checks if entry["name"] == "backup:corpus")
    assert corpus["ok"] is False
    assert corpus["blocking"] is True


# ── offsite copy age: offsite_state in latest.json (rule key backup_offsite) ──


def _offsite_manifest(tmp_path: Path, state: object, name: str = "latest.json") -> str:
    path = tmp_path / name
    payload = {"schema": 1, "run_id": "20261206T030000Z", "finished_at": _iso(1), "status": "ok"}
    if state is not _ABSENT:
        payload["offsite_state"] = state
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


_ABSENT = object()


def test_offsite_fresh_success_has_no_alert(tmp_path):
    from scripts.alert_check import check_offsite_age

    state = {"enabled": True, "since": _iso(100), "last_success": {"run_id": "r", "finished_at": _iso(2)}}
    assert check_offsite_age(_offsite_manifest(tmp_path, state), 50.0) is None


def test_offsite_success_51_hours_old_alerts(tmp_path):
    from scripts.alert_check import check_offsite_age

    state = {"enabled": True, "since": _iso(100), "last_success": {"run_id": "r", "finished_at": _iso(51)}}
    alert = check_offsite_age(_offsite_manifest(tmp_path, state), 50.0)
    assert alert is not None
    assert alert["key"] == "backup_offsite"
    assert alert["severity"] == "warning"
    assert "50" in alert["detail"] or "51" in alert["detail"]
    assert "never" not in alert["detail"]


def test_offsite_never_succeeded_alerts_with_never(tmp_path):
    from scripts.alert_check import check_offsite_age

    state = {"enabled": True, "since": _iso(60), "last_success": None}
    alert = check_offsite_age(_offsite_manifest(tmp_path, state), 50.0)
    assert alert is not None
    assert alert["key"] == "backup_offsite"
    assert "never" in alert["detail"]


def test_offsite_disabled_has_no_alert(tmp_path):
    from scripts.alert_check import check_offsite_age

    state = {"enabled": False, "since": None, "last_success": {"run_id": "r", "finished_at": _iso(400)}}
    assert check_offsite_age(_offsite_manifest(tmp_path, state), 50.0) is None


def test_offsite_key_absent_has_no_alert(tmp_path):
    from scripts.alert_check import check_offsite_age

    assert check_offsite_age(_offsite_manifest(tmp_path, _ABSENT), 50.0) is None


def test_offsite_reenabled_with_old_success_has_no_alert(tmp_path):
    from scripts.alert_check import check_offsite_age

    state = {"enabled": True, "since": _iso(1), "last_success": {"run_id": "r", "finished_at": _iso(60)}}
    assert check_offsite_age(_offsite_manifest(tmp_path, state), 50.0) is None


def test_offsite_unreadable_or_malformed_manifest_does_not_raise(tmp_path):
    from scripts.alert_check import check_offsite_age

    assert check_offsite_age(str(tmp_path / "missing.json"), 50.0) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert check_offsite_age(str(bad), 50.0) is None

    malformed = {"enabled": True, "since": "nope", "last_success": {"finished_at": 7}}
    alert = check_offsite_age(_offsite_manifest(tmp_path, malformed, "malformed.json"), 50.0)
    assert alert is not None
    assert alert["key"] == "backup_offsite"


def test_offsite_max_age_setting_falls_back_on_bad_value(monkeypatch):
    from scripts import alert_check as ac

    monkeypatch.delenv("ALERT_OFFSITE_MAX_AGE_HOURS", raising=False)
    assert ac.offsite_max_age_hours() == 50.0
    monkeypatch.setenv("ALERT_OFFSITE_MAX_AGE_HOURS", "12")
    assert ac.offsite_max_age_hours() == 12.0
    for bad in ("abc", "nan", "-3", ""):
        monkeypatch.setenv("ALERT_OFFSITE_MAX_AGE_HOURS", bad)
        assert ac.offsite_max_age_hours() == 50.0, bad


def test_run_appends_offsite_alert_and_reports_it(alert_env, monkeypatch):
    import scripts.alert_check as ac

    _patch_alert_inputs(monkeypatch)
    offsite_alert = {"key": "backup_offsite", "severity": "warning", "title": "t", "detail": "d"}
    monkeypatch.setattr(ac, "check_offsite_age", lambda path, age: offsite_alert)

    report = ac.run(dry_run=True)

    assert report["backup_offsite"] == offsite_alert
    assert offsite_alert in report["alerts"]


def test_run_crashed_offsite_check_does_not_break_alerting(alert_env, monkeypatch):
    import scripts.alert_check as ac

    _patch_alert_inputs(monkeypatch)

    def boom(path, age):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(ac, "check_offsite_age", boom)

    report = ac.run(dry_run=True)

    assert report["backup_offsite"]["key"] == "backup_offsite"
    assert report["backup_offsite"]["severity"] == "warning"
    assert report["dry_run"] is True
