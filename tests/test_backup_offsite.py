"""Tests for scripts/backup_offsite.py (plan, encryption, uploads, prune).

No network and no real credentials: boto3 is replaced with an in-memory fake S3
client, gpg is either injected or exercised on a throwaway test key.
"""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import sys
import tarfile
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import backup_offsite

RUN_ID = "20261206T030001Z"
ENCRYPTION_KEY = "test-key"
PREFIX = "sightline-backups"
DB_ARTIFACT = "reliefweb_20261206_0300.db"
CHROMA_ARTIFACT = "reliefweb_chroma_20261206_0300"
ENV_ARTIFACT = "env_20261206_0300"

ENV = {
    "R2_BACKUP_ENABLED": "true",
    "R2_ACCESS_KEY_ID": "test-key",
    "R2_SECRET_ACCESS_KEY": "test-secret",
    "R2_BUCKET": "test-bucket",
    "R2_ENDPOINT_URL": "https://r2.example.test",
    "R2_BACKUP_PREFIX": PREFIX,
    "R2_BACKUP_RETENTION_DAYS": "30",
    "BACKUP_ENCRYPTION_KEY": ENCRYPTION_KEY,
}


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FakeS3:
    """In-memory stand-in for a boto3 S3 client."""

    def __init__(self, fail_markers: tuple[str, ...] = ()) -> None:
        self.fail_markers = fail_markers
        self.uploads: list[tuple[str, str, bytes]] = []
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def upload_file(self, filename: str, bucket: str, key: str) -> None:
        if any(marker in key for marker in self.fail_markers):
            raise RuntimeError("simulated upload failure")
        payload = Path(filename).read_bytes()
        self.uploads.append((bucket, key, payload))
        self.objects[key] = payload

    def list_objects_v2(
        self,
        Bucket: str,
        Prefix: str = "",
        ContinuationToken: str | None = None,
    ) -> dict[str, object]:
        keys = sorted(key for key in self.objects if key.startswith(Prefix))
        return {"Contents": [{"Key": key} for key in keys], "IsTruncated": False}

    def delete_object(self, Bucket: str, Key: str) -> None:
        self.deleted.append(Key)
        self.objects.pop(Key, None)


@pytest.fixture()
def backup_tree(tmp_path: Path) -> tuple[Path, dict[str, object]]:
    """Create a backup directory with artifacts and a matching manifest dict."""
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()

    database = backup_dir / DB_ARTIFACT
    database.write_bytes(b"sqlite-database-bytes")

    chroma = backup_dir / CHROMA_ARTIFACT
    chroma.mkdir()
    (chroma / "chroma.sqlite3").write_bytes(b"chroma-sqlite-index")
    (chroma / "collection").mkdir()
    (chroma / "collection" / "data.bin").write_bytes(b"0123456789")

    env_artifact = backup_dir / ENV_ARTIFACT
    env_artifact.write_bytes(b"API_KEY=not-a-real-key\n")

    manifest: dict[str, object] = {
        "schema": 1,
        "run_id": RUN_ID,
        "status": "ok",
        "stores": {
            "reliefweb": {
                "artifact": DB_ARTIFACT,
                "status": "ok",
                "bytes": database.stat().st_size,
                "sha256": _sha256(database),
            },
            "chats": {"artifact": "chats_20261206_0300.db", "status": "failed", "error": "backup failed"},
        },
        "directories": {"chroma": {"artifact": CHROMA_ARTIFACT, "status": "ok"}},
        "files": {
            "env": {"artifact": ENV_ARTIFACT, "status": "ok", "bytes": env_artifact.stat().st_size},
            "credential_master_key": {"artifact": "credential_master.key_20261206_0300", "status": "not_applicable"},
        },
        "failures": [],
    }
    return backup_dir, manifest


@pytest.fixture()
def fake_s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    client = FakeS3()
    monkeypatch.setattr(backup_offsite, "_s3_client", lambda config: client)
    return client


def _copy_encryptor(src: Path, dst: Path, key: str) -> None:
    dst.write_bytes(b"ENCRYPTED|" + src.read_bytes() + b"|END")


def _recording_encryptor(
    calls: list[tuple[Path, Path, str]],
    sources: dict[str, bytes] | None = None,
) -> backup_offsite.Encryptor:
    def encrypt(src: Path, dst: Path, key: str) -> None:
        payload = src.read_bytes()
        calls.append((src, dst, key))
        if sources is not None:
            sources[src.name] = payload
        dst.write_bytes(b"ENCRYPTED|" + payload + b"|END")

    return encrypt


# 1. Missing / incomplete configuration is reported, never raised.
def test_missing_config_returns_not_configured_without_s3(monkeypatch, backup_tree) -> None:
    backup_dir, manifest = backup_tree

    def _forbidden(config) -> None:
        raise AssertionError("_s3_client must not be called when offsite is not configured")

    monkeypatch.setattr(backup_offsite, "_s3_client", _forbidden)

    result = backup_offsite.upload_manifest(manifest, backup_dir, {})
    assert result["status"] == "not_configured"
    assert result["objects"] == []
    assert result["bytes_uploaded"] == 0
    assert "R2_BACKUP_ENABLED" in result["reason"]
    assert manifest["failures"] == []

    incomplete = dict(ENV)
    incomplete.pop("R2_BUCKET")
    incomplete["R2_SECRET_ACCESS_KEY"] = "super-secret-value"
    result = backup_offsite.upload_manifest(manifest, backup_dir, incomplete)
    assert result["status"] == "not_configured"
    assert "R2_BUCKET" in result["reason"]
    assert "super-secret-value" not in json.dumps(result)
    assert "super-secret-value" not in json.dumps(manifest)


# 2. The plan only contains status=="ok" artifacts and flattens all sections.
def test_plan_includes_only_ok_artifacts_and_flattens_sections(backup_tree) -> None:
    backup_dir, manifest = backup_tree
    outside = backup_dir.parent / "outside.db"
    outside.write_bytes(b"outside the backup dir")
    manifest["files"]["escaped"] = {"artifact": "../outside.db", "status": "ok"}

    plan = backup_offsite.build_plan(manifest, backup_dir)

    assert [(item.section, item.store, item.artifact, item.exists) for item in plan] == [
        ("stores", "reliefweb", DB_ARTIFACT, True),
        ("directories", "chroma", CHROMA_ARTIFACT, True),
        ("files", "env", ENV_ARTIFACT, True),
    ]
    assert all(item.artifact != "chats_20261206_0300.db" for item in plan)
    assert all("outside" not in item.artifact for item in plan)


# 3. Injected encryptor: encrypted uploads recorded with sha256/bytes, temp files gone.
def test_injected_encryptor_uploads_and_cleans_temp_files(fake_s3, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    calls: list[tuple[Path, Path, str]] = []
    encryptor = _recording_encryptor(calls)

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV, encryptor=encryptor)

    assert result["status"] == "ok", result["reason"]
    assert result["reason"] == ""
    assert len(result["objects"]) == 4  # three ok artifacts + manifest.json
    by_store = {obj["store"]: obj for obj in result["objects"]}
    assert set(by_store) == {"reliefweb", "chroma", "env", "manifest"}

    db_object = by_store["reliefweb"]
    assert db_object["key"] == f"{PREFIX}/{RUN_ID}/{DB_ARTIFACT}.gpg"
    encrypted = fake_s3.objects[db_object["key"]]
    assert encrypted.startswith(b"ENCRYPTED|")
    assert b"sqlite-database-bytes" in encrypted
    assert db_object["sha256"] == hashlib.sha256(encrypted).hexdigest()
    assert db_object["bytes"] == len(encrypted)
    assert by_store["chroma"]["key"] == f"{PREFIX}/{RUN_ID}/{CHROMA_ARTIFACT}.gpg"
    assert by_store["env"]["key"] == f"{PREFIX}/{RUN_ID}/{ENV_ARTIFACT}.gpg"
    assert result["bytes_uploaded"] == sum(obj["bytes"] for obj in result["objects"])

    manifest_object = by_store["manifest"]
    assert manifest_object["key"] == f"{PREFIX}/{RUN_ID}/manifest.json"
    uploaded_manifest = json.loads(fake_s3.objects[manifest_object["key"]])
    assert uploaded_manifest["run_id"] == RUN_ID

    assert {key for _, _, key in calls} == {ENCRYPTION_KEY}
    assert {src.name for src, _, _ in calls} == {DB_ARTIFACT, f"{CHROMA_ARTIFACT}.tar.gz", ENV_ARTIFACT}
    # Each ciphertext temp file was written before its upload and removed after.
    temp_names = {dst.name for _, dst, _ in calls}
    assert len(temp_names) == 3
    for expected_suffix in (DB_ARTIFACT, CHROMA_ARTIFACT, ENV_ARTIFACT):
        assert any(name.endswith(f"{expected_suffix}.gpg") for name in temp_names)
    assert not list(backup_dir.rglob("*.gpg"))
    assert not list(backup_dir.rglob("*.tar.gz"))
    assert not [path for path in backup_dir.iterdir() if path.name.startswith(".offsite-")]


# 4. Chroma directory snapshots are tarred before encryption.
def test_chroma_directory_is_tarred_before_encryption(fake_s3, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    tarballs: dict[str, bytes] = {}

    def encryptor(src: Path, dst: Path, key: str) -> None:
        payload = src.read_bytes()
        if src.name.endswith(".tar.gz"):
            tarballs[src.name] = payload
        dst.write_bytes(b"ENCRYPTED|" + payload + b"|END")

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV, encryptor=encryptor)

    assert result["status"] == "ok", result["reason"]
    assert list(tarballs) == [f"{CHROMA_ARTIFACT}.tar.gz"]
    with tarfile.open(fileobj=io.BytesIO(tarballs[f"{CHROMA_ARTIFACT}.tar.gz"]), mode="r:gz") as archive:
        names = set(archive.getnames())
    assert f"{CHROMA_ARTIFACT}/chroma.sqlite3" in names
    assert f"{CHROMA_ARTIFACT}/collection/data.bin" in names

    chroma_key = f"{PREFIX}/{RUN_ID}/{CHROMA_ARTIFACT}.gpg"
    assert fake_s3.objects[chroma_key].startswith(b"ENCRYPTED|")
    assert not list(backup_dir.rglob("*.tar.gz"))


# 5. Prune deletes only run prefixes older than the retention window.
def test_prune_deletes_only_old_run_prefixes(fake_s3, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    now = datetime.now(UTC)
    fmt = "%Y%m%dT%H%M%SZ"
    old_run = (now - timedelta(days=45)).strftime(fmt)
    recent_run = (now - timedelta(days=5)).strftime(fmt)
    old_keys = {
        f"{PREFIX}/{old_run}/reliefweb_20261022_0300.db.gpg",
        f"{PREFIX}/{old_run}/manifest.json",
    }
    untouched_keys = {
        f"{PREFIX}/{recent_run}/reliefweb_20261130_0300.db.gpg",
        f"{PREFIX}/not-a-run/manifest.json",
        "other-prefix/20200101T000000Z/manifest.json",
    }
    for key in old_keys | untouched_keys:
        fake_s3.objects[key] = b"existing"

    current_manifest = dict(manifest, run_id=now.strftime(fmt))
    result = backup_offsite.upload_manifest(
        current_manifest,
        backup_dir,
        ENV,
        encryptor=_copy_encryptor,
        prune=True,
    )

    assert result["status"] == "ok", result["reason"]
    assert set(fake_s3.deleted) == old_keys
    for key in untouched_keys:
        assert key in fake_s3.objects
    for obj in result["objects"]:
        assert obj["key"] in fake_s3.objects


# 5b. The newest run is never pruned, even when it is already older than retention.
def test_prune_keeps_newest_run_even_when_stale(fake_s3) -> None:
    now = datetime.now(UTC)
    fmt = "%Y%m%dT%H%M%SZ"
    oldest_run = (now - timedelta(days=60)).strftime(fmt)
    newest_run = (now - timedelta(days=40)).strftime(fmt)
    oldest_key = f"{PREFIX}/{oldest_run}/manifest.json"
    newest_key = f"{PREFIX}/{newest_run}/manifest.json"
    fake_s3.objects[oldest_key] = b"a"
    fake_s3.objects[newest_key] = b"b"

    config, reason = backup_offsite.load_config(ENV)
    assert config is not None
    assert reason == ""
    deleted = backup_offsite._prune_older_runs(fake_s3, config, "20261231T000000Z")

    assert deleted == [oldest_key]
    assert newest_key in fake_s3.objects


# 5c. Retention is skipped when the upload phase failed, so old copies survive.
def test_prune_is_skipped_when_upload_phase_failed(monkeypatch, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    now = datetime.now(UTC)
    fmt = "%Y%m%dT%H%M%SZ"
    old_run = (now - timedelta(days=45)).strftime(fmt)
    old_key = f"{PREFIX}/{old_run}/manifest.json"
    client = FakeS3(fail_markers=(ENV_ARTIFACT,))
    client.objects[old_key] = b"existing"
    monkeypatch.setattr(backup_offsite, "_s3_client", lambda config: client)

    current_manifest = dict(manifest, run_id=now.strftime(fmt))
    result = backup_offsite.upload_manifest(
        current_manifest,
        backup_dir,
        ENV,
        encryptor=_copy_encryptor,
        prune=True,
    )

    assert result["status"] == "failed"
    assert client.deleted == []
    assert old_key in client.objects


# 6. One failed upload is recorded and reported; the caller is not interrupted.
def test_upload_failure_is_recorded_and_does_not_raise(monkeypatch, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    client = FakeS3(fail_markers=(ENV_ARTIFACT,))
    monkeypatch.setattr(backup_offsite, "_s3_client", lambda config: client)

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV, encryptor=_copy_encryptor)

    assert result["status"] == "failed"
    stores = {obj["store"] for obj in result["objects"]}
    assert {"reliefweb", "chroma", "manifest"} <= stores
    assert "env" not in stores
    assert result["objects"], "successful uploads must stand even when one artifact fails"
    assert result["bytes_uploaded"] == sum(obj["bytes"] for obj in result["objects"])
    assert result["reason"]

    offsite_failures = [entry for entry in manifest["failures"] if entry["stage"] == "offsite"]
    assert [entry["store"] for entry in offsite_failures] == ["env"]
    assert "simulated upload failure" in offsite_failures[0]["error"]
    assert [path for path in backup_dir.rglob("*.gpg")] == []


def test_ok_artifact_missing_on_disk_is_a_failure_not_an_exception(fake_s3, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    (backup_dir / ENV_ARTIFACT).unlink()

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV, encryptor=_copy_encryptor)

    assert result["status"] == "failed"
    assert "artifact missing" in result["reason"]
    offsite_failures = [entry for entry in manifest["failures"] if entry["stage"] == "offsite"]
    assert [entry["store"] for entry in offsite_failures] == ["env"]
    assert {"reliefweb", "chroma"} <= {obj["store"] for obj in result["objects"]}


def test_encryption_failure_aborts_before_any_upload(fake_s3, backup_tree) -> None:
    backup_dir, manifest = backup_tree

    def failing_encryptor(src: Path, dst: Path, key: str) -> None:
        raise RuntimeError("gpg exploded")

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV, encryptor=failing_encryptor)

    assert result["status"] == "failed"
    assert result["objects"] == []
    assert fake_s3.uploads == []
    assert "gpg exploded" in result["reason"]
    assert [path for path in backup_dir.rglob("*.gpg")] == []
    assert not [path for path in backup_dir.iterdir() if path.name.startswith(".offsite-")]


def test_escaped_artifact_path_fails_loudly_but_other_uploads_stand(fake_s3, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    (backup_dir.parent / "outside.db").write_bytes(b"outside the backup dir")
    manifest["files"]["escaped"] = {"artifact": "../outside.db", "status": "ok"}

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV, encryptor=_copy_encryptor)

    assert result["status"] == "failed"
    assert {"reliefweb", "chroma", "env"} <= {obj["store"] for obj in result["objects"]}
    offsite_failures = [entry for entry in manifest["failures"] if entry["stage"] == "offsite"]
    assert [entry["store"] for entry in offsite_failures] == ["escaped"]
    assert "outside the backup directory" in offsite_failures[0]["error"]


def test_invalid_run_id_fails_without_uploading(fake_s3, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    manifest["run_id"] = "not-a-timestamp"

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV, encryptor=_copy_encryptor)

    assert result["status"] == "failed"
    assert "run_id" in result["reason"]
    assert result["objects"] == []
    assert fake_s3.uploads == []
    assert [path for path in backup_dir.rglob("*.gpg")] == []


# 7. boto3 is called lazily with the R2 endpoint style from the design.
def test_s3_client_uses_endpoint_and_credentials(monkeypatch) -> None:
    captured: dict[str, object] = {}

    def fake_client(service_name: str, **kwargs: object) -> object:
        captured["service"] = service_name
        captured.update(kwargs)
        return object()

    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=fake_client))
    config, reason = backup_offsite.load_config(ENV)
    assert config is not None
    assert reason == ""

    backup_offsite._s3_client(config)

    assert captured == {
        "service": "s3",
        "endpoint_url": "https://r2.example.test",
        "aws_access_key_id": "test-key",
        "aws_secret_access_key": "test-secret",
    }


# 8. The real gpg path: round-trip verification passes and no plaintext is uploaded.
@pytest.mark.skipif(shutil.which("gpg") is None, reason="gpg is not installed")
def test_default_gpg_encryption_roundtrip_uploads_ciphertext_only(fake_s3, backup_tree) -> None:
    backup_dir, manifest = backup_tree

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV)

    assert result["status"] == "ok", result["reason"]
    ciphertexts = [fake_s3.objects[obj["key"]] for obj in result["objects"] if obj["key"].endswith(".gpg")]
    assert len(ciphertexts) == 3
    for payload in ciphertexts:
        assert b"sqlite-database-bytes" not in payload
        assert b"chroma-sqlite-index" not in payload
        assert b"API_KEY=not-a-real-key" not in payload
    assert result["bytes_uploaded"] == sum(obj["bytes"] for obj in result["objects"])
    assert [path for path in backup_dir.rglob("*.gpg")] == []
    assert [path for path in backup_dir.rglob("*.tar.gz")] == []


# 9. CLI dry-run: reports the plan, never creates a client or uploads.
def test_cli_dry_run_reports_plan_without_uploading(monkeypatch, capsys, tmp_path, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    env_file = tmp_path / "offsite.env"
    env_file.write_text("".join(f"{key}={value}\n" for key, value in ENV.items()), encoding="utf-8")

    def _forbidden(config) -> None:
        raise AssertionError("dry-run must not create an S3 client")

    monkeypatch.setattr(backup_offsite, "_s3_client", _forbidden)

    exit_code = backup_offsite.main(
        [
            "--manifest",
            str(manifest_path),
            "--backup-dir",
            str(backup_dir),
            "--dry-run",
            "--env-file",
            str(env_file),
        ]
    )

    assert exit_code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "skipped"
    assert result["bytes_uploaded"] == 0
    assert {obj["store"] for obj in result["objects"]} == {"reliefweb", "chroma", "env"}
    assert all(obj["key"].startswith(f"{PREFIX}/{RUN_ID}/") for obj in result["objects"])


def test_cli_not_configured_exits_zero(capsys, tmp_path, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    env_file = tmp_path / "offsite.env"
    env_file.write_text("R2_BACKUP_ENABLED=false\n", encoding="utf-8")

    exit_code = backup_offsite.main(
        [
            "--manifest",
            str(manifest_path),
            "--backup-dir",
            str(backup_dir),
            "--env-file",
            str(env_file),
        ]
    )

    assert exit_code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "not_configured"
