"""Tests for scripts/restore_backup.py (verified nightly-manifest restore).

Builds synthetic backups in ``tmp_path`` with the exact manifest shape produced by
``scripts/backup_run.py`` (design §2): SQLite stores, a tar.gz directory snapshot, a raw
Chroma directory snapshot (tree hash), small files and a ``not_applicable`` key entry.
Covers the isolated roundtrip, tamper/missing-artifact refusals, WAL sidecar cleanup, tar
path traversal, SQLite validation failure, verify-only, age-converted ``.gz`` fallbacks and
the guarded live restore.

Only the standard library plus pytest fixtures are used.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "restore_backup.py"
TS = "20261206_0300"
RUN_ID = "20261206T030001Z"


# ── fixture helpers ─────────────────────────────────────────────────────────


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_tree(root: Path) -> str:
    """Mirror of the backup job's deterministic tree hash (contract used by restore)."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        digest.update(path.relative_to(root).as_posix().encode())
        digest.update(b"\x00")
        digest.update(sha256_file(path).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def directory_stats(root: Path) -> tuple[int, int]:
    files = [path for path in root.rglob("*") if path.is_file()]
    return len(files), sum(path.stat().st_size for path in files)


def make_sqlite(path: Path, tables: dict[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        for table, payloads in tables.items():
            connection.execute(f'CREATE TABLE "{table}" (id INTEGER PRIMARY KEY, payload TEXT)')
            connection.executemany(f'INSERT INTO "{table}" (payload) VALUES (?)', [(payload,) for payload in payloads])
        connection.commit()
    finally:
        connection.close()


def make_tar_gz(path: Path, members: dict[str, bytes]) -> None:
    with tarfile.open(path, "w:gz") as archive:
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            info.mode = 0o600
            archive.addfile(info, io.BytesIO(payload))


def age_convert_directory(directory: Path) -> Path:
    """Mirror backup_run's in-place age conversion: <dir> -> <dir>.tar.gz."""
    archive = Path(str(directory) + ".tar.gz")
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(directory, arcname=".")
    shutil.rmtree(directory)
    return archive


def run_cli(*args: str | Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *[str(arg) for arg in args]],
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=180,
    )


def build_backup(tmp_path: Path) -> dict:
    """Create a synthetic backup directory + manifest matching backup_run's output."""
    backup = tmp_path / "backups"
    backup.mkdir()

    reliefweb = backup / f"reliefweb_{TS}.db"
    make_sqlite(reliefweb, {"reports": ["r1", "r2", "r3"], "chunks": ["c1", "c2"]})
    chats = backup / f"chats_{TS}.db"
    make_sqlite(chats, {"users": ["u1", "u2"], "chats": ["c1"], "chat_messages": ["m1", "m2", "m3"]})

    output = backup / f"output_{TS}.tar.gz"
    make_tar_gz(
        output,
        {
            "reports/afghanistan.json": b'{"ok": true}',
            "data_quality/latest.json": b'{"score": 1.0}',
        },
    )
    chroma = backup / f"reliefweb_chroma_{TS}"
    make_sqlite(chroma / "chroma.sqlite3", {"embeddings": ["e1", "e2"]})
    (chroma / "segment-a").mkdir()
    (chroma / "segment-a" / "data_level0.bin").write_bytes(b"vector-bytes")

    env = backup / f"env_{TS}"
    env.write_text("SECRET_KEY=test-only\nCREDENTIAL_MASTER_KEY=test-key\n", encoding="utf-8")

    chroma_files, chroma_bytes = directory_stats(chroma)
    manifest: dict = {
        "schema": 1,
        "run_id": RUN_ID,
        "started_at": "2026-12-06T03:00:01+00:00",
        "finished_at": "2026-12-06T03:04:12+00:00",
        "duration_seconds": 251.4,
        "status": "ok",
        "host": "test-host",
        "release": "unknown",
        "backup_dir": str(backup),
        "disk": {"free_bytes_before": 0, "free_bytes_after": 0, "min_free_bytes": 0},
        "stores": {
            "reliefweb": {
                "artifact": reliefweb.name,
                "source": "/var/lib/docker/volumes/reliefweb_db/_data/reliefweb.db",
                "method": "sqlite-backup",
                "required": True,
                "status": "ok",
                "bytes": reliefweb.stat().st_size,
                "sha256": sha256_file(reliefweb),
                "integrity": "ok",
                "rows": {"reports": 3, "chunks": 2},
                "error": "",
            },
            "chats": {
                "artifact": chats.name,
                "source": "/var/lib/docker/volumes/reliefweb_db/_data/chats.db",
                "method": "sqlite-backup",
                "required": True,
                "status": "ok",
                "bytes": chats.stat().st_size,
                "sha256": sha256_file(chats),
                "integrity": "ok",
                "rows": {"users": 2},
                "error": "",
            },
        },
        "directories": {
            "chroma": {
                "artifact": chroma.name,
                "source": "/var/lib/docker/volumes/chroma_data/_data",
                "method": "dir-copy",
                "required": False,
                "status": "ok",
                "bytes": chroma_bytes,
                "files": chroma_files,
                "sha256": sha256_tree(chroma),
                "error": "",
            },
            "output": {
                "artifact": output.name,
                "source": "/var/lib/docker/volumes/output_data/_data",
                "method": "tar",
                "required": True,
                "status": "ok",
                "bytes": output.stat().st_size,
                "sha256": sha256_file(output),
                "error": "",
            },
        },
        "files": {
            "env": {
                "artifact": env.name,
                "source": "/opt/reliefagent/data/.env",
                "method": "copy",
                "required": True,
                "status": "ok",
                "bytes": env.stat().st_size,
                "sha256": sha256_file(env),
                "error": "",
            },
            "credential_master_key": {
                "artifact": f"credential_master_key_{TS}",
                "source": "/var/lib/docker/volumes/reliefweb_db/_data/credential_master.key",
                "method": "copy",
                "required": False,
                "status": "not_applicable",
                "error": "file absent; key material is CREDENTIAL_MASTER_KEY in the backed-up .env",
            },
        },
        "retention": {"deleted": [], "kept": {}, "errors": []},
        "offsite": {"status": "skipped", "reason": "test", "objects": [], "bytes_uploaded": 0},
        "failures": [],
    }
    manifest_path = backup / f"manifest_{RUN_ID}.json"
    write_manifest(manifest_path, manifest)
    return {
        "backup_dir": backup,
        "manifest_path": manifest_path,
        "manifest": manifest,
        "reliefweb": reliefweb,
        "chats": chats,
        "output": output,
        "chroma": chroma,
        "env": env,
    }


def write_manifest(path: Path, manifest: dict) -> None:
    path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def load_manifest(fixture: dict) -> dict:
    return json.loads(Path(fixture["manifest_path"]).read_text(encoding="utf-8"))


def store_manifest(fixture: dict, manifest: dict) -> None:
    write_manifest(Path(fixture["manifest_path"]), manifest)


def refresh_entry(manifest: dict, group: str, key: str, artifact: Path) -> None:
    entry = manifest[group][key]
    entry["bytes"] = artifact.stat().st_size
    entry["sha256"] = sha256_file(artifact)


def entry_by_key(report: dict, key: str) -> dict:
    matches = [entry for entry in report["entries"] if entry["key"] == key]
    assert len(matches) == 1, report["entries"]
    return matches[0]


# ── 1. isolated roundtrip ───────────────────────────────────────────────────


def test_isolated_roundtrip_restores_and_writes_report(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 0, result.stderr
    restored_db = output / f"reliefweb_{TS}.db"
    assert restored_db.is_file()
    assert oct(restored_db.stat().st_mode & 0o777) == "0o600"
    connection = sqlite3.connect(restored_db)
    try:
        assert connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 3
        assert connection.execute("SELECT payload FROM reports ORDER BY id LIMIT 1").fetchone()[0] == "r1"
    finally:
        connection.close()
    assert (output / f"chats_{TS}.db").is_file()
    assert (output / f"output_{TS}" / "reports" / "afghanistan.json").is_file()
    assert (output / f"reliefweb_chroma_{TS}" / "chroma.sqlite3").is_file()
    assert (output / f"reliefweb_chroma_{TS}" / "segment-a" / "data_level0.bin").is_file()
    restored_env = output / f"env_{TS}"
    assert restored_env.read_text(encoding="utf-8").startswith("SECRET_KEY=test-only")
    assert oct(restored_env.stat().st_mode & 0o777) == "0o600"

    report_path = output / "restore_report.json"
    assert report_path.is_file()
    assert oct(report_path.stat().st_mode & 0o777) == "0o600"
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["schema"] == 1
    assert report["mode"] == "isolated"
    assert report["status"] == "ok"
    assert report["manifest"]["run_id"] == RUN_ID
    assert report["validation"]["sqlite_files"] == 3  # reliefweb + chats + chroma
    reliefweb_entry = entry_by_key(report, "reliefweb")
    assert reliefweb_entry["integrity"] == "ok"
    assert reliefweb_entry["rows"] == {"reports": 3, "chunks": 2}
    assert entry_by_key(report, "chroma")["integrity"] == "ok"
    assert [skip["key"] for skip in report["skipped"]] == ["credential_master_key"]
    assert not list(output.rglob("*-wal")), "validation must not leave WAL sidecars in the restore target"
    assert not list(output.rglob("*-shm")), "validation must not leave SHM sidecars in the restore target"

    # Store subset selection.
    subset = tmp_path / "restore-subset"
    subset_result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", subset, "--stores", "chats")
    assert subset_result.returncode == 0, subset_result.stderr
    assert (subset / f"chats_{TS}.db").is_file()
    assert not (subset / f"reliefweb_{TS}.db").exists()
    subset_report = json.loads((subset / "restore_report.json").read_text(encoding="utf-8"))
    assert [entry["key"] for entry in subset_report["entries"]] == ["chats"]


# ── 2./3. tampered / missing artifacts are refused before any write ────────


def test_tampered_sha256_refused_without_writes(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    manifest = load_manifest(fixture)
    manifest["stores"]["reliefweb"]["sha256"] = "0" * 64
    store_manifest(fixture, manifest)
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "checksum mismatch" in result.stderr
    assert "reliefweb" in result.stderr
    assert not output.exists(), "no target must be created before checksum verification passes"


def test_missing_artifact_refused(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    Path(fixture["reliefweb"]).unlink()
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "artifact missing" in result.stderr
    assert f"reliefweb_{TS}.db" in result.stderr
    assert not output.exists()


# ── 4. stale WAL sidecars in the target are removed ─────────────────────────


def test_stale_wal_sidecars_removed_before_restore(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    output = tmp_path / "restore"
    output.mkdir()
    stale_wal = output / f"reliefweb_{TS}.db-wal"
    stale_shm = output / f"reliefweb_{TS}.db-shm"
    stale_wal.write_bytes(b"stale-wal-frames")
    stale_shm.write_bytes(b"stale-shm")

    result = run_cli(
        "--manifest",
        fixture["manifest_path"],
        "--output-dir",
        output,
        "--confirm",
    )

    assert result.returncode == 0, result.stderr
    assert not stale_wal.exists()
    assert not stale_shm.exists()
    assert (output / f"reliefweb_{TS}.db").is_file()
    report = json.loads((output / "restore_report.json").read_text(encoding="utf-8"))
    assert f"reliefweb_{TS}.db-wal" in report["wal_removed"]
    assert f"reliefweb_{TS}.db-shm" in report["wal_removed"]


# ── 5. tar path traversal is rejected ───────────────────────────────────────


def test_tar_path_traversal_rejected(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    malicious = Path(fixture["output"])
    make_tar_gz(malicious, {"../evil.txt": b"evil"})
    manifest = load_manifest(fixture)
    refresh_entry(manifest, "directories", "output", malicious)
    store_manifest(fixture, manifest)
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "unsafe tar member" in result.stderr
    assert not (tmp_path / "evil.txt").exists()
    assert not output.exists()


# ── 6. corrupt SQLite payload -> validation failure (exit 1) ────────────────


def test_corrupt_sqlite_payload_fails_validation(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    corrupt = Path(fixture["reliefweb"])
    corrupt.write_bytes(b"this is not a sqlite database\n" * 10)
    manifest = load_manifest(fixture)
    refresh_entry(manifest, "stores", "reliefweb", corrupt)
    store_manifest(fixture, manifest)
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 1, result.stdout + result.stderr
    assert (output / f"reliefweb_{TS}.db").is_file()
    report = json.loads((output / "restore_report.json").read_text(encoding="utf-8"))
    assert report["status"] == "failed"
    assert entry_by_key(report, "reliefweb")["integrity"] == "failed"
    assert report["validation"]["integrity_failures"]
    # Non-SQLite entries still restore; only the bad DB is reported as failed.
    assert (output / f"chats_{TS}.db").is_file()


# ── 7. guarded live restore ─────────────────────────────────────────────────


def test_into_live_requires_confirm_and_creates_pre_restore_backup(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    live = tmp_path / "live-data"
    live.mkdir()
    make_sqlite(live / "reliefweb.db", {"reports": ["old-live-row"]})

    refused = run_cli("--manifest", fixture["manifest_path"], "--into-live", live)
    assert refused.returncode == 2
    assert "--confirm-live" in refused.stderr
    assert "docker stop" in refused.stderr
    assert "-wal" in refused.stderr
    connection = sqlite3.connect(live / "reliefweb.db")
    try:
        assert connection.execute("SELECT payload FROM reports").fetchone()[0] == "old-live-row"
    finally:
        connection.close()

    no_replace = run_cli("--manifest", fixture["manifest_path"], "--into-live", live, "--confirm-live")
    assert no_replace.returncode == 2
    assert "--replace" in no_replace.stderr

    (live / "reliefweb.db-wal").write_bytes(b"stale-wal-frames")
    (live / "reliefweb.db-shm").write_bytes(b"stale-shm")
    replaced = run_cli(
        "--manifest",
        fixture["manifest_path"],
        "--into-live",
        live,
        "--confirm-live",
        "--replace",
    )
    assert replaced.returncode == 0, replaced.stderr
    assert "Required live cut-over steps" in replaced.stdout
    backups = sorted(live.glob("reliefweb.db.*.pre-restore.bak"))
    assert len(backups) == 1, list(live.iterdir())
    assert Path(str(backups[0]) + "-wal").is_file(), "WAL state must be preserved in the pre-restore backup"
    assert not (live / "reliefweb.db-wal").exists(), "stale WAL must be removed from the live target"
    assert not (live / "reliefweb.db-shm").exists(), "stale SHM must be removed from the live target"
    connection = sqlite3.connect(backups[0])
    try:
        assert connection.execute("SELECT payload FROM reports").fetchone()[0] == "old-live-row"
    finally:
        connection.close()
    connection = sqlite3.connect(live / "reliefweb.db")
    try:
        assert connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 3
        assert connection.execute("SELECT payload FROM reports ORDER BY id LIMIT 1").fetchone()[0] == "r1"
    finally:
        connection.close()
    assert not (live / f"reliefweb_{TS}.db").exists(), "live restore must use the canonical DB name"


def test_live_restore_refuses_when_target_db_is_open(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    live = tmp_path / "live-data"
    live.mkdir()
    make_sqlite(live / "reliefweb.db", {"reports": ["old-live-row"]})
    holder = sqlite3.connect(live / "reliefweb.db")
    try:
        assert holder.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 1
        result = run_cli(
            "--manifest",
            fixture["manifest_path"],
            "--into-live",
            live,
            "--confirm-live",
            "--replace",
        )
    finally:
        holder.close()
    assert result.returncode == 2, result.stdout + result.stderr
    assert "in use" in result.stderr
    assert not list(live.glob("*.pre-restore.bak"))


# ── extra: verify-only, partial policy, compressed fallbacks, safety guards ─


def test_verify_only_checks_without_writing(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    backup_dir = Path(fixture["backup_dir"])
    before = sorted(path.name for path in backup_dir.iterdir())

    result = run_cli("--manifest", fixture["manifest_path"], "--verify-only")

    assert result.returncode == 0, result.stderr
    assert "mode=verify-only" in result.stdout
    assert "directories/chroma" in result.stdout and "integrity=ok" in result.stdout
    assert sorted(path.name for path in backup_dir.iterdir()) == before
    assert not list(backup_dir.glob("*-wal")) and not list(backup_dir.glob("*-shm"))

    manifest = load_manifest(fixture)
    manifest["stores"]["chats"]["sha256"] = "f" * 64
    store_manifest(fixture, manifest)
    tampered = run_cli("--manifest", fixture["manifest_path"], "--verify-only")
    assert tampered.returncode == 2
    assert "checksum mismatch" in tampered.stderr


def test_partial_manifest_requires_allow_partial(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    manifest = load_manifest(fixture)
    manifest["status"] = "failed"
    store_manifest(fixture, manifest)

    refused = run_cli("--manifest", fixture["manifest_path"], "--output-dir", tmp_path / "a")
    assert refused.returncode == 2
    assert "--allow-partial" in refused.stderr
    assert not (tmp_path / "a").exists()

    allowed = run_cli(
        "--manifest",
        fixture["manifest_path"],
        "--output-dir",
        tmp_path / "b",
        "--allow-partial",
    )
    assert allowed.returncode == 0, allowed.stderr
    assert (tmp_path / "b" / f"reliefweb_{TS}.db").is_file()


def test_age_converted_gzip_fallback_is_verified_and_restored(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    plain = Path(fixture["reliefweb"])
    compressed = Path(str(plain) + ".gz")
    compressed.write_bytes(gzip.compress(plain.read_bytes()))
    plain.unlink()
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 0, result.stderr
    restored = output / f"reliefweb_{TS}.db"
    assert restored.is_file()
    connection = sqlite3.connect(restored)
    try:
        assert connection.execute("SELECT COUNT(*) FROM reports").fetchone()[0] == 3
    finally:
        connection.close()
    report = json.loads((output / "restore_report.json").read_text(encoding="utf-8"))
    assert entry_by_key(report, "reliefweb")["compressed_fallback"] is True


def test_verify_only_verifies_age_converted_directory_tree_hash(tmp_path: Path) -> None:
    """Regression: --verify-only must enforce the tree hash of a <dir>.tar.gz fallback.

    The manifest hashes the directory with backup_run.sha256_tree; after the backup job
    age-converts the directory in place the fallback archive content must still be hashed
    and compared, exactly like the isolated restore path does.
    """
    fixture = build_backup(tmp_path)
    backup_dir = Path(fixture["backup_dir"])
    age_convert_directory(Path(fixture["chroma"]))
    before = sorted(path.name for path in backup_dir.iterdir())

    intact = run_cli("--manifest", fixture["manifest_path"], "--verify-only")
    assert intact.returncode == 0, intact.stderr
    assert "directories/chroma" in intact.stdout

    original = load_manifest(fixture)
    tampered = load_manifest(fixture)
    tampered["directories"]["chroma"]["sha256"] = "0" * 64
    store_manifest(fixture, tampered)
    verify_refused = run_cli("--manifest", fixture["manifest_path"], "--verify-only")
    restore_refused = run_cli("--manifest", fixture["manifest_path"], "--output-dir", tmp_path / "restore")
    assert verify_refused.returncode == 2, verify_refused.stdout
    assert "checksum mismatch" in verify_refused.stderr
    assert "directories/chroma" in verify_refused.stderr
    assert restore_refused.returncode == 2, restore_refused.stdout
    assert not (tmp_path / "restore").exists()

    size_mismatch = json.loads(json.dumps(original))
    size_mismatch["directories"]["chroma"]["bytes"] = original["directories"]["chroma"]["bytes"] + 1
    store_manifest(fixture, size_mismatch)
    size_refused = run_cli("--manifest", fixture["manifest_path"], "--verify-only")
    assert size_refused.returncode == 2
    assert "size mismatch" in size_refused.stderr

    files_mismatch = json.loads(json.dumps(original))
    files_mismatch["directories"]["chroma"]["files"] = original["directories"]["chroma"]["files"] + 1
    store_manifest(fixture, files_mismatch)
    files_refused = run_cli("--manifest", fixture["manifest_path"], "--verify-only")
    assert files_refused.returncode == 2
    assert "file-count mismatch" in files_refused.stderr

    # verify-only stays read-only and must not leave WAL/SHM next to the backup artifacts.
    store_manifest(fixture, original)
    final = run_cli("--manifest", fixture["manifest_path"], "--verify-only")
    assert final.returncode == 0, final.stderr
    assert sorted(path.name for path in backup_dir.iterdir()) == before
    assert not list(backup_dir.rglob("*-wal")) and not list(backup_dir.rglob("*-shm"))


def test_verify_only_tree_hash_matches_extracted_layout(tmp_path: Path) -> None:
    """The streaming tar tree hash must match sha256_tree over the extracted layout.

    Uses names where plain string ordering and pathlib's component-wise ordering differ
    ("a/z" vs "a-b"), plus a "." path component that extraction normalizes.
    """
    fixture = build_backup(tmp_path)
    chroma = Path(fixture["chroma"])
    (chroma / "a").mkdir()
    (chroma / "a" / "z").write_bytes(b"nested")
    (chroma / "a-b").write_bytes(b"dash")
    (chroma / "a.txt").write_bytes(b"txt")
    (chroma / "B").write_bytes(b"upper")
    (chroma / "dir").mkdir()
    (chroma / "dir" / "file.json").write_bytes(b"{}")
    manifest = load_manifest(fixture)
    files, total = directory_stats(chroma)
    manifest["directories"]["chroma"]["sha256"] = sha256_tree(chroma)
    manifest["directories"]["chroma"]["bytes"] = total
    manifest["directories"]["chroma"]["files"] = files
    store_manifest(fixture, manifest)
    age_convert_directory(chroma)

    result = run_cli("--manifest", fixture["manifest_path"], "--verify-only")

    assert result.returncode == 0, result.stderr
    restored = run_cli("--manifest", fixture["manifest_path"], "--output-dir", tmp_path / "restore")
    assert restored.returncode == 0, restored.stderr
    assert (tmp_path / "restore" / f"reliefweb_chroma_{TS}" / "a" / "z").is_file()


def test_verify_only_rejects_tar_path_traversal_directory_fallback(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    chroma = Path(fixture["chroma"])
    make_tar_gz(Path(str(chroma) + ".tar.gz"), {"../evil.txt": b"evil"})
    shutil.rmtree(chroma)

    result = run_cli("--manifest", fixture["manifest_path"], "--verify-only")

    assert result.returncode == 2, result.stdout
    assert "unsafe tar member" in result.stderr
    assert not (tmp_path / "evil.txt").exists()


def test_age_converted_chroma_directory_tar_fallback(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    age_convert_directory(Path(fixture["chroma"]))
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 0, result.stderr
    restored = output / f"reliefweb_chroma_{TS}"
    assert (restored / "chroma.sqlite3").is_file()
    assert (restored / "segment-a" / "data_level0.bin").read_bytes() == b"vector-bytes"
    report = json.loads((output / "restore_report.json").read_text(encoding="utf-8"))
    entry = entry_by_key(report, "chroma")
    assert entry["compressed_fallback"] is True
    assert entry["integrity"] == "ok"


def test_directory_entry_can_be_a_tar_gz(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    chroma = Path(fixture["chroma"])
    archive = Path(fixture["backup_dir"]) / f"reliefweb_chroma_{TS}.tar.gz"
    with tarfile.open(archive, "w:gz") as handle:
        handle.add(chroma, arcname=".")
    shutil.rmtree(chroma)
    manifest = load_manifest(fixture)
    entry = manifest["directories"]["chroma"]
    entry["artifact"] = archive.name
    entry["method"] = "tar"
    entry.pop("files", None)
    refresh_entry(manifest, "directories", "chroma", archive)
    store_manifest(fixture, manifest)
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 0, result.stderr
    restored = output / f"reliefweb_chroma_{TS}"
    assert (restored / "chroma.sqlite3").is_file()
    report = json.loads((output / "restore_report.json").read_text(encoding="utf-8"))
    assert entry_by_key(report, "chroma")["integrity"] == "ok"

    # An explicit .tar.gz directory artifact is verified on the compressed file itself.
    verified = run_cli("--manifest", fixture["manifest_path"], "--verify-only")
    assert verified.returncode == 0, verified.stderr
    tampered = load_manifest(fixture)
    tampered["directories"]["chroma"]["sha256"] = "0" * 64
    store_manifest(fixture, tampered)
    refused = run_cli("--manifest", fixture["manifest_path"], "--verify-only")
    assert refused.returncode == 2
    assert "checksum mismatch" in refused.stderr


def test_declared_gz_artifact_is_decompressed(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    plain = Path(fixture["reliefweb"])
    compressed = Path(str(plain) + ".gz")
    compressed.write_bytes(gzip.compress(plain.read_bytes()))
    plain.unlink()
    manifest = load_manifest(fixture)
    entry = manifest["stores"]["reliefweb"]
    entry["artifact"] = compressed.name
    refresh_entry(manifest, "stores", "reliefweb", compressed)
    store_manifest(fixture, manifest)
    output = tmp_path / "restore"

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 0, result.stderr
    restored = output / f"reliefweb_{TS}.db"
    assert restored.is_file()
    assert not restored.with_name(restored.name + ".gz").exists()


def test_non_empty_output_dir_needs_confirm(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)
    output = tmp_path / "restore"
    output.mkdir()
    keep = output / "keep.txt"
    keep.write_text("do not clobber", encoding="utf-8")

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", output)

    assert result.returncode == 2
    assert "--confirm" in result.stderr
    assert keep.read_text(encoding="utf-8") == "do not clobber"
    assert not (output / f"reliefweb_{TS}.db").exists()


def test_output_dir_cannot_be_the_backup_dir(tmp_path: Path) -> None:
    fixture = build_backup(tmp_path)

    result = run_cli("--manifest", fixture["manifest_path"], "--output-dir", fixture["backup_dir"])

    assert result.returncode == 2
    assert "backup" in result.stderr.lower()
