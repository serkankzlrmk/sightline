"""Tests for the nightly backup runner (scripts/backup_run.py)."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from scripts import backup_run

DB_TABLES = {
    "reliefweb.db": ("reports", "chunks"),
    "chats.db": ("users", "chats", "chat_messages"),
    "errors.db": ("error_events", "error_stats_minute"),
    "growth.db": ("leads", "access_requests"),
    "indicators.db": ("indicator_points",),
    "obs.db": ("turns", "tool_calls"),
    "proposal.db": ("proposals", "proposal_v2_setups"),
    "mcp_oauth.db": ("oauth_clients", "oauth_tokens", "api_keys"),
    "mcp_events.db": ("mcp_events", "mcp_quota_daily"),
}


def _make_db(path: Path, tables: tuple[str, ...], rows: int = 1, wal: bool = False) -> sqlite3.Connection | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    for table in tables:
        conn.execute(f'CREATE TABLE IF NOT EXISTS "{table}" (id INTEGER PRIMARY KEY, payload TEXT)')
        for index in range(rows):
            conn.execute(f'INSERT INTO "{table}" (payload) VALUES (?)', (f"row-{index}",))
    conn.commit()
    if wal:
        return conn  # caller keeps it open to keep the WAL non-empty
    conn.close()
    return None


def build_fixture(tmp_path: Path, keep: int = 3) -> tuple[Path, Path]:
    root = tmp_path / "host"
    vol = root / "volumes"
    data = vol / "reliefweb_db" / "_data"
    mcp = vol / "mcp_state" / "_data"
    chroma = vol / "chroma_data" / "_data"
    output = vol / "output_data" / "_data"
    data.mkdir(parents=True)
    mcp.mkdir(parents=True)
    (chroma / "segment-a").mkdir(parents=True)
    (chroma / "chroma.sqlite3").write_bytes(b"sqlite-bytes")
    (chroma / "segment-a" / "data_level0.bin").write_bytes(b"vector-bytes")
    (output / "reports").mkdir(parents=True)
    (output / "reports" / "afghanistan_report.json").write_text('{"ok": true}', encoding="utf-8")
    (output / "proposal.pdf").write_bytes(b"%PDF-1.4")
    for name, tables in DB_TABLES.items():
        target = mcp if name in {"mcp_oauth.db", "mcp_events.db"} else data
        _make_db(target / name, tables)
    (data / "proposal_usage.jsonl").write_text('{"event": "x"}\n', encoding="utf-8")
    (data / "ingest_status.json").write_text('{"status": "completed"}', encoding="utf-8")
    (data / ".last_daily_run").write_text("2026-12-05\n", encoding="utf-8")
    (data / "proposal_donors").mkdir()
    (data / "proposal_donors" / "echo.json").write_text('{"donor": "ECHO"}', encoding="utf-8")
    (data / "eval").mkdir()
    (data / "eval" / "golden.json").write_text('{"cases": []}', encoding="utf-8")
    (root / "firebase-service-account.json").write_text('{"type": "service_account"}', encoding="utf-8")
    env_file = root / "prod.env"
    env_file.write_text(
        "SECRET_KEY=test-secret\nCREDENTIAL_MASTER_KEY=test-master-key\nR2_BACKUP_ENABLED=false\n",
        encoding="utf-8",
    )
    backup_dir = root / "backups"
    backup_dir.mkdir()
    # Old artifacts for retention: 20 per family with staggered mtimes.
    now = time.time() - 10 * 86400
    for index in range(20):
        for name in (f"reliefweb_202601{index:02d}_0300.db", f"chats_202601{index:02d}_0300.db"):
            path = backup_dir / name
            path.write_bytes(b"old")
            os.utime(path, (now + index, now + index))
        chroma_artifact = backup_dir / f"reliefweb_chroma_202601{index:02d}_0300.tar.gz"
        chroma_artifact.write_bytes(b"old-chroma")
        os.utime(chroma_artifact, (now + index, now + index))
    old_chroma_dir = backup_dir / "reliefweb_chroma_20251231_0300"
    old_chroma_dir.mkdir()
    (old_chroma_dir / "chroma.sqlite3").write_bytes(b"old-dir")
    os.utime(old_chroma_dir, (now - 86400, now - 86400))
    config = {
        "volumes_root": str(vol),
        "data_dir": str(data),
        "mcp_state_dir": str(mcp),
        "chroma_dir": str(chroma),
        "output_dir": str(output),
        "proposal_donors_dir": str(data / "proposal_donors"),
        "eval_dir": str(data / "eval"),
        "env_file": str(env_file),
        "firebase_sa_path": str(root / "firebase-service-account.json"),
        "proposal_usage_path": str(data / "proposal_usage.jsonl"),
        "ingest_status_path": str(data / "ingest_status.json"),
        "last_daily_run_path": str(data / ".last_daily_run"),
        "credential_master_key_path": str(data / "credential_master.key"),
        "backup_dir": str(backup_dir),
        "keep": keep,
        "manifest_keep": 2,
        "gzip_after_days": 1,
        "min_free_bytes": 0,
        "offsite": False,
    }
    config_path = root / "backup.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    return config_path, backup_dir


def _load_latest(backup_dir: Path) -> dict:
    return json.loads((backup_dir / "latest.json").read_text(encoding="utf-8"))


def test_backup_run_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    exit_code = backup_run.main(["--config", str(config_path)])
    assert exit_code == 0
    out = capsys.readouterr().out
    assert "Backup complete!" in out

    manifest = _load_latest(backup_dir)
    assert manifest["schema"] == backup_run.SCHEMA_VERSION
    assert manifest["status"] == "ok"
    assert manifest["failures"] == []
    assert (backup_dir / f"manifest_{manifest['run_id']}.json").exists()

    reliefweb = manifest["stores"]["reliefweb"]
    assert reliefweb["status"] == "ok"
    assert reliefweb["integrity"] == "ok"
    artifact = backup_dir / reliefweb["artifact"]
    assert artifact.stat().st_size == reliefweb["bytes"]
    assert backup_run.sha256_file(artifact) == reliefweb["sha256"]
    assert reliefweb["rows"]["reports"] == 1

    assert manifest["files"]["env"]["status"] == "ok"
    assert oct((backup_dir / manifest["files"]["env"]["artifact"]).stat().st_mode & 0o777) == "0o600"
    assert manifest["files"]["firebase_sa"]["status"] == "ok"
    assert manifest["files"]["credential_master_key"]["status"] == "not_applicable"
    assert (backup_dir / manifest["directories"]["output"]["artifact"]).exists()
    chroma_dir = backup_dir / manifest["directories"]["chroma"]["artifact"]
    assert (chroma_dir / "chroma.sqlite3").exists()
    assert oct((backup_dir / "latest.json").stat().st_mode & 0o777) == "0o600"


def test_wal_rows_survive_online_backup(tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    data = tmp_path / "host" / "volumes" / "reliefweb_db" / "_data"
    wal_conn = _make_db(data / "chats.db", ("users",), rows=2, wal=True)
    try:
        # Committed rows live only in the -wal file while this connection is open.
        assert (data / "chats.db-wal").exists()
        manifest = backup_run.run(backup_run.BackupConfig.load(config_path))
        assert manifest["status"] == "ok"
        artifact = backup_dir / manifest["stores"]["chats"]["artifact"]
        conn = sqlite3.connect(f"file:{artifact}?mode=ro", uri=True)
        try:
            assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 3
        finally:
            conn.close()
    finally:
        wal_conn.close()


def test_missing_required_store_fails_loudly(tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    (tmp_path / "host" / "volumes" / "reliefweb_db" / "_data" / "obs.db").unlink()
    exit_code = backup_run.main(["--config", str(config_path)])
    assert exit_code == 1
    manifest = _load_latest(backup_dir)
    assert manifest["status"] == "failed"
    assert any(item["store"] == "obs" for item in manifest["failures"])


def test_missing_optional_source_is_warn_only(tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    (tmp_path / "host" / "firebase-service-account.json").unlink()
    exit_code = backup_run.main(["--config", str(config_path)])
    assert exit_code == 0
    manifest = _load_latest(backup_dir)
    assert manifest["status"] == "warn"
    assert any(item["store"] == "firebase_sa" for item in manifest["failures"])


def test_retention_families_are_separate_and_bounded(tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path, keep=3)
    backup_run.main(["--config", str(config_path)])
    reliefweb = [
        path
        for path in backup_dir.glob("reliefweb_*")
        if not path.name.startswith("reliefweb_chroma_") and path.suffix in {".db", ".gz"}
    ]
    chroma = list(backup_dir.glob("reliefweb_chroma_*"))
    assert len(reliefweb) == 3, [path.name for path in reliefweb]
    assert len(chroma) == 3, [path.name for path in chroma]
    # The shared 14-slot bug would have made these compete; each family is capped independently.
    assert not (backup_dir / "reliefweb_20260100_0300.db").exists()
    manifest = _load_latest(backup_dir)
    assert manifest["retention"]["kept"]["reliefweb"] == 3
    assert manifest["retention"]["kept"]["chroma"] == 3


def test_manifest_retention(tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path, keep=3)
    backup_run.main(["--config", str(config_path)])
    (backup_dir / "manifest_20260101T000000Z.json").write_text("{}", encoding="utf-8")
    (backup_dir / "manifest_20260102T000000Z.json").write_text("{}", encoding="utf-8")
    backup_run.main(["--config", str(config_path)])
    manifests = sorted(backup_dir.glob("manifest_*.json"))
    assert len(manifests) == 2  # manifest_keep=2


def test_df_gate_aborts_before_writing(tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    payload = json.loads(Path(config_path).read_text(encoding="utf-8"))
    payload["min_free_bytes"] = 10**18
    Path(config_path).write_text(json.dumps(payload), encoding="utf-8")
    exit_code = backup_run.main(["--config", str(config_path)])
    assert exit_code == 2
    assert not (backup_dir / "latest.json").exists()


def test_unknown_config_key_is_rejected(tmp_path: Path) -> None:
    config_path, _backup_dir = build_fixture(tmp_path)
    payload = json.loads(Path(config_path).read_text(encoding="utf-8"))
    payload["not_a_setting"] = 1
    Path(config_path).write_text(json.dumps(payload), encoding="utf-8")
    assert backup_run.main(["--config", str(config_path)]) == 2


def test_offsite_handoff_records_result(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    env_file = tmp_path / "host" / "prod.env"
    env_file.write_text(
        "SECRET_KEY=test-secret\nCREDENTIAL_MASTER_KEY=test-master-key\n"
        "R2_BACKUP_ENABLED=true\nBACKUP_ENCRYPTION_KEY=test-key\n",
        encoding="utf-8",
    )
    payload = json.loads(Path(config_path).read_text(encoding="utf-8"))
    payload["offsite"] = True
    Path(config_path).write_text(json.dumps(payload), encoding="utf-8")

    def fake_uploader(manifest: dict, backup_dir_arg: Path, env: dict) -> dict:
        assert manifest["status"] in {"ok", "warn"}
        assert env["BACKUP_ENCRYPTION_KEY"] == "test-key"
        return {
            "status": "ok",
            "objects": [{"store": "reliefweb", "key": "x", "sha256": "y", "bytes": 1}],
            "bytes_uploaded": 1,
        }

    monkeypatch.setattr(backup_run, "load_offsite_uploader", lambda: fake_uploader)
    exit_code = backup_run.main(["--config", str(config_path)])
    assert exit_code == 0
    manifest = _load_latest(backup_dir)
    assert manifest["offsite"]["status"] == "ok"
    assert manifest["offsite"]["bytes_uploaded"] == 1


def test_config_reports_unknown_release_hash(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    monkeypatch.delenv("RELEASE_SHA", raising=False)
    backup_run.main(["--config", str(config_path)])
    assert _load_latest(backup_dir)["release"] == "unknown"


def test_fresh_chroma_snapshot_is_never_age_converted(tmp_path: Path) -> None:
    """A fresh Chroma dir inherits the live volume mtime: it must be stamped+protected."""
    config_path, backup_dir = build_fixture(tmp_path)
    chroma_source = tmp_path / "host" / "volumes" / "chroma_data" / "_data"
    old = time.time() - 10 * 86400
    os.utime(chroma_source, (old, old))
    payload = json.loads(Path(config_path).read_text(encoding="utf-8"))
    payload["gzip_after_days"] = 0  # aggressive conversion: only the protect set may survive
    Path(config_path).write_text(json.dumps(payload), encoding="utf-8")
    manifest = backup_run.run(backup_run.BackupConfig.load(config_path))
    artifact = backup_dir / manifest["directories"]["chroma"]["artifact"]
    assert artifact.is_dir(), "the current Chroma snapshot was age-converted in its own run"
    assert (artifact / "chroma.sqlite3").exists()
    assert manifest["status"] == "ok"


def test_current_run_artifacts_survive_mixed_mtime_retention(tmp_path: Path) -> None:
    """Current-run copies must survive even when the source file carries an old mtime."""
    config_path, backup_dir = build_fixture(tmp_path, keep=3)
    usage = tmp_path / "host" / "volumes" / "reliefweb_db" / "_data" / "proposal_usage.jsonl"
    old = time.time() - 30 * 86400
    os.utime(usage, (old, old))
    for index in range(20):
        sibling = backup_dir / f"proposal_usage_202601{index:02d}_0300.jsonl"
        sibling.write_text("{}", encoding="utf-8")
    manifest = backup_run.run(backup_run.BackupConfig.load(config_path))
    current = backup_dir / manifest["files"]["proposal_usage"]["artifact"]
    assert current.exists(), "retention deleted the current run's proposal_usage artifact"
    assert manifest["status"] == "ok"


def test_artifacts_are_private(tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    manifest = backup_run.run(backup_run.BackupConfig.load(config_path))
    assert oct(backup_dir.stat().st_mode & 0o777) == "0o700"
    parallelism = [
        backup_dir / manifest["files"]["env"]["artifact"],
        backup_dir / manifest["files"]["firebase_sa"]["artifact"],
        backup_dir / manifest["stores"]["chats"]["artifact"],
    ]
    for path in parallelism:
        assert oct(path.stat().st_mode & 0o777) == "0o600"
    chroma_dir = backup_dir / manifest["directories"]["chroma"]["artifact"]
    assert oct(chroma_dir.stat().st_mode & 0o777) == "0o700"
    for file in chroma_dir.rglob("*"):
        if file.is_file():
            assert oct(file.stat().st_mode & 0o777) == "0o600"


def test_missing_env_file_optional_at_runtime(tmp_path: Path) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    (tmp_path / "host" / "prod.env").unlink()
    exit_code = backup_run.main(["--config", str(config_path)])
    assert exit_code == 0
    manifest = _load_latest(backup_dir)
    assert manifest["status"] == "warn"
    assert manifest["files"]["env"]["status"] == "skipped"


# ── offsite_state: last successful offsite copy and when offsite was enabled ──


def _set_offsite_env(root: Path, enabled: bool) -> None:
    (root / "prod.env").write_text(
        "SECRET_KEY=test-secret\nCREDENTIAL_MASTER_KEY=test-master-key\n"
        f"R2_BACKUP_ENABLED={'true' if enabled else 'false'}\nBACKUP_ENCRYPTION_KEY=test-key\n",
        encoding="utf-8",
    )


def _offsite_run(
    config_path: Path,
    backup_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    upload: dict | None = None,
    no_offsite: bool = False,
) -> dict:
    """Run one backup (uploader stubbed) and return the resulting latest.json."""
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["offsite"] = True
    config_path.write_text(json.dumps(payload), encoding="utf-8")
    result = upload or {"status": "ok", "objects": [], "bytes_uploaded": 1}
    monkeypatch.setattr(
        backup_run,
        "load_offsite_uploader",
        lambda: lambda manifest, backup_dir_arg, env: dict(result),
    )
    args = ["--config", str(config_path)] + (["--no-offsite"] if no_offsite else [])
    backup_run.main(args)
    return _load_latest(backup_dir)


def test_successful_upload_then_no_offsite_run_keeps_last_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    _set_offsite_env(tmp_path / "host", enabled=True)
    first = _offsite_run(config_path, backup_dir, monkeypatch)
    state = first["offsite_state"]
    assert state["enabled"] is True
    assert state["since"] == first["started_at"]
    assert state["last_success"] == {"run_id": first["run_id"], "finished_at": first["finished_at"]}

    second = _offsite_run(config_path, backup_dir, monkeypatch, no_offsite=True)
    assert second["offsite"]["status"] == "skipped"
    assert second["offsite_state"]["enabled"] is True
    assert second["offsite_state"]["since"] == state["since"]
    assert second["offsite_state"]["last_success"] == state["last_success"]


def test_failed_upload_keeps_previous_last_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    _set_offsite_env(tmp_path / "host", enabled=True)
    first = _offsite_run(config_path, backup_dir, monkeypatch)
    previous = first["offsite_state"]["last_success"]

    failed = _offsite_run(
        config_path,
        backup_dir,
        monkeypatch,
        upload={"status": "failed", "reason": "upload refused", "objects": [], "bytes_uploaded": 0},
    )
    assert failed["offsite"]["status"] == "failed"
    assert failed["offsite_state"]["last_success"] == previous


def test_disable_then_reenable_resets_since(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    _set_offsite_env(tmp_path / "host", enabled=True)
    enabled_run = _offsite_run(config_path, backup_dir, monkeypatch)
    last_success = enabled_run["offsite_state"]["last_success"]

    _set_offsite_env(tmp_path / "host", enabled=False)
    disabled_run = _offsite_run(config_path, backup_dir, monkeypatch)
    assert disabled_run["offsite_state"] == {
        "enabled": False,
        "since": None,
        "last_success": last_success,
    }

    _set_offsite_env(tmp_path / "host", enabled=True)
    reenabled = _offsite_run(config_path, backup_dir, monkeypatch)
    assert reenabled["offsite_state"]["enabled"] is True
    assert reenabled["offsite_state"]["since"] == reenabled["started_at"]
    assert reenabled["offsite_state"]["last_success"] == {
        "run_id": reenabled["run_id"],
        "finished_at": reenabled["finished_at"],
    }


@pytest.mark.parametrize(
    "previous",
    [
        "{not json",
        "[]",
        '{"schema": 1, "run_id": "old"}',
        '{"schema": 1, "offsite_state": "garbage"}',
        '{"schema": 1, "offsite_state": {"enabled": true, "since": "nope", "last_success": 7}}',
    ],
)
def test_corrupt_or_old_latest_json_is_tolerated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, previous: str
) -> None:
    config_path, backup_dir = build_fixture(tmp_path)
    _set_offsite_env(tmp_path / "host", enabled=True)
    (backup_dir / "latest.json").write_text(previous, encoding="utf-8")

    manifest = _offsite_run(config_path, backup_dir, monkeypatch)
    state = manifest["offsite_state"]
    assert state["enabled"] is True
    assert state["since"] == manifest["started_at"]
    assert state["last_success"] == {"run_id": manifest["run_id"], "finished_at": manifest["finished_at"]}
