"""Tests for scripts/backup_offsite.py (plan, encryption, uploads, prune, fetch).

No network and no real credentials: boto3 is replaced with an in-memory fake S3
client, gpg is either injected, replaced by a reversible fake cipher, or
exercised on a throwaway test key.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

import pytest

from scripts import backup_offsite, backup_run, restore_backup
from tests.test_backup_run import build_fixture

RUN_ID = "20261206T030001Z"
OLDER_RUN_ID = "20261201T030001Z"
MIDDLE_RUN_ID = "20261210T030001Z"
NEWEST_RUN_ID = "20261220T030001Z"
ENCRYPTION_KEY = "test-key"
PREFIX = "sightline-backups"
DB_ARTIFACT = "reliefweb_20261206_0300.db"
CHROMA_ARTIFACT = "reliefweb_chroma_20261206_0300"
ENV_ARTIFACT = "env_20261206_0300"
MANIFEST_NAME = "manifest.json"
GPG_MISSING = pytest.mark.skipif(shutil.which("gpg") is None, reason="gpg is not installed")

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


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_env_file(path: Path, values: dict[str, str]) -> Path:
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    return path


class FakeS3:
    """In-memory stand-in for a boto3 S3 client."""

    def __init__(self, fail_markers: tuple[str, ...] = ()) -> None:
        self.fail_markers = fail_markers
        self.uploads: list[tuple[str, str, bytes]] = []
        self.objects: dict[str, bytes] = {}
        self.deleted: list[str] = []
        self.downloads: list[str] = []

    def upload_file(self, filename: str, bucket: str, key: str) -> None:
        if any(marker in key for marker in self.fail_markers):
            raise RuntimeError("simulated upload failure")
        payload = Path(filename).read_bytes()
        self.uploads.append((bucket, key, payload))
        self.objects[key] = payload

    def download_file(self, bucket: str, key: str, filename: str) -> None:
        if key not in self.objects:
            raise RuntimeError(f"simulated missing object: {key}")
        self.downloads.append(key)
        Path(filename).write_bytes(self.objects[key])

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


FAKE_GPG_HEADER = b"FAKE-GPG\n"


def _fake_key(passphrase: str) -> bytes:
    return hashlib.sha256(passphrase.encode("utf-8")).digest()


def _xor(data: bytes, key: bytes) -> bytes:
    return bytes(byte ^ key[index % len(key)] for index, byte in enumerate(data))


def _fake_gpg_encrypt(source: Path, target: Path, passphrase: str) -> None:
    """Reversible stand-in for gpg: a header with a key check, then XOR with the key."""
    key = _fake_key(passphrase)
    target.write_bytes(FAKE_GPG_HEADER + key[:8] + _xor(source.read_bytes(), key))


def _fake_gpg_decrypt(source: Path, target: Path, passphrase: str) -> None:
    key = _fake_key(passphrase)
    prefix = FAKE_GPG_HEADER + key[:8]
    data = source.read_bytes()
    if not data.startswith(prefix):
        raise RuntimeError("gpg exited with 2: decryption failed (fake cipher)")
    target.write_bytes(_xor(data[len(prefix) :], key))


@pytest.fixture()
def fake_cipher(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_offsite, "_gpg_encrypt", _fake_gpg_encrypt)
    monkeypatch.setattr(backup_offsite, "_gpg_decrypt", _fake_gpg_decrypt)


@pytest.fixture()
def clean_offsite_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep developer or CI R2 settings out of the merged process environment."""
    for key in ENV:
        monkeypatch.delenv(key, raising=False)


@pytest.fixture()
def deps_present(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(backup_offsite, "_missing_dependencies", lambda **_kwargs: [])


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


def _seed_run(
    backup_dir: Path,
    manifest: dict[str, object],
    run_id: str,
    status: str | None = None,
) -> None:
    """Upload one run through the real upload path (fake cipher and fake S3 active)."""
    current = dict(manifest, run_id=run_id)
    if status is not None:
        current["status"] = status
    result = backup_offsite.upload_manifest(current, backup_dir, ENV)
    assert result["status"] == "ok", result["reason"]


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


@pytest.mark.parametrize(
    ("section", "artifact", "expected"),
    [
        ("stores", "reliefweb_20261206_0300.db", "reliefweb_20261206_0300.db.gpg"),
        ("files", "env_20261206_0300", "env_20261206_0300.gpg"),
        ("directories", CHROMA_ARTIFACT, f"{CHROMA_ARTIFACT}.tar.gz.gpg"),
        ("directories", "output_20261206_0300.tar.gz", "output_20261206_0300.tar.gz.gpg"),
    ],
)
def test_object_name_marks_directory_snapshots_as_tarballs(section, artifact, expected) -> None:
    assert backup_offsite._object_name(section, artifact) == expected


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
    assert by_store["chroma"]["key"] == f"{PREFIX}/{RUN_ID}/{CHROMA_ARTIFACT}.tar.gz.gpg"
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


# 4. Chroma directory snapshots are tarred before encryption, rooted at ".".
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
        names = {str(PurePosixPath(name)) for name in archive.getnames()}
    assert "chroma.sqlite3" in names
    assert "collection/data.bin" in names
    assert f"{CHROMA_ARTIFACT}/chroma.sqlite3" not in names

    chroma_key = f"{PREFIX}/{RUN_ID}/{CHROMA_ARTIFACT}.tar.gz.gpg"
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
    assert fake_s3.deleted[0].endswith("/manifest.json")
    for key in untouched_keys:
        assert key in fake_s3.objects
    for obj in result["objects"]:
        assert obj["key"] in fake_s3.objects


def test_prune_ignores_keys_outside_run_prefixes(fake_s3, fake_cipher) -> None:
    now = datetime.now(UTC)
    fmt = "%Y%m%dT%H%M%SZ"
    old_run = (now - timedelta(days=45)).strftime(fmt)
    old_key = f"{PREFIX}/{old_run}/manifest.json"
    recent_key = f"{PREFIX}/{(now - timedelta(days=5)).strftime(fmt)}/manifest.json"
    source_pdf = f"{PREFIX}/source-pdfs/20200101T000000Z/report.pdf"
    fake_s3.objects[old_key] = b"old"
    fake_s3.objects[recent_key] = b"recent"
    fake_s3.objects[source_pdf] = b"pdf"
    fake_s3.objects[f"{PREFIX}/latest.json"] = b"not a run"

    config, reason = backup_offsite.load_config(ENV)
    assert config is not None, reason
    deleted = backup_offsite._prune_older_runs(fake_s3, config, now.strftime(fmt))

    assert deleted == [old_key]
    assert source_pdf in fake_s3.objects
    assert f"{PREFIX}/latest.json" in fake_s3.objects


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


def test_prune_is_skipped_when_manifest_status_is_failed(fake_s3, fake_cipher, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    now = datetime.now(UTC)
    fmt = "%Y%m%dT%H%M%SZ"
    old_key = f"{PREFIX}/{(now - timedelta(days=45)).strftime(fmt)}/manifest.json"
    fake_s3.objects[old_key] = b"existing"

    result = backup_offsite.upload_manifest(
        dict(manifest, run_id=now.strftime(fmt), status="failed"),
        backup_dir,
        ENV,
        prune=True,
    )

    assert result["status"] == "ok", result["reason"]
    assert fake_s3.deleted == []
    assert old_key in fake_s3.objects


# 6. One failed upload is recorded and reported; the caller is not interrupted.
def test_upload_failure_is_recorded_and_does_not_raise(monkeypatch, backup_tree) -> None:
    backup_dir, manifest = backup_tree
    client = FakeS3(fail_markers=(ENV_ARTIFACT,))
    monkeypatch.setattr(backup_offsite, "_s3_client", lambda config: client)

    result = backup_offsite.upload_manifest(manifest, backup_dir, ENV, encryptor=_copy_encryptor)

    assert result["status"] == "failed"
    stores = {obj["store"] for obj in result["objects"]}
    assert {"reliefweb", "chroma"} <= stores
    assert "env" not in stores
    assert "manifest" not in stores, "manifest.json marks a complete run and must not be written after a failure"
    assert not any(key.endswith("/manifest.json") for key in client.objects)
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


def test_s3_client_disables_default_checksums_before_boto3_import(monkeypatch) -> None:
    seen: dict[str, str | None] = {}

    def fake_client(service_name: str, **kwargs: object) -> object:
        seen["request"] = os.environ.get("AWS_REQUEST_CHECKSUM_CALCULATION")
        seen["response"] = os.environ.get("AWS_RESPONSE_CHECKSUM_VALIDATION")
        return object()

    monkeypatch.delenv("AWS_REQUEST_CHECKSUM_CALCULATION", raising=False)
    monkeypatch.delenv("AWS_RESPONSE_CHECKSUM_VALIDATION", raising=False)
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=fake_client))
    config, _reason = backup_offsite.load_config(ENV)
    assert config is not None

    backup_offsite._s3_client(config)

    assert seen == {"request": "when_required", "response": "when_required"}


# 8. The real gpg path: round-trip verification passes and no plaintext is uploaded.
@GPG_MISSING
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
def test_cli_dry_run_reports_plan_without_uploading(monkeypatch, capsys, tmp_path, backup_tree, deps_present) -> None:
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
    keys = {obj["key"] for obj in result["objects"]}
    assert f"{PREFIX}/{RUN_ID}/{CHROMA_ARTIFACT}.tar.gz.gpg" in keys


def test_cli_dry_run_with_missing_dependencies_exits_1_even_when_disabled(
    monkeypatch, capsys, tmp_path, backup_tree
) -> None:
    backup_dir, manifest = backup_tree
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    env_file = _write_env_file(tmp_path / "offsite.env", {"R2_BACKUP_ENABLED": "false"})
    monkeypatch.setattr(backup_offsite, "_missing_dependencies", lambda **_kwargs: ["gpg binary"])

    exit_code = backup_offsite.main(
        ["--manifest", str(manifest_path), "--backup-dir", str(backup_dir), "--dry-run", "--env-file", str(env_file)]
    )

    assert exit_code == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "failed"
    assert "gpg binary" in result["reason"]


def test_missing_dependencies_names_boto3_and_gpg(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "boto3", None)
    monkeypatch.setattr(backup_offsite.shutil, "which", lambda name: None)

    assert backup_offsite._missing_dependencies(require_gpg=True) == [
        "boto3 Python package",
        "gpg binary",
    ]
    assert backup_offsite._missing_dependencies(require_gpg=False) == ["boto3 Python package"]


def test_cli_not_configured_exits_zero(capsys, tmp_path, backup_tree, deps_present) -> None:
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


@pytest.mark.parametrize(
    "argv",
    [
        ["--fetch", RUN_ID],
        ["--list-runs", "--fetch", RUN_ID, "--output-dir", "out"],
        ["--list-runs", "--dry-run"],
        ["--fetch", RUN_ID, "--output-dir", "out", "--prune"],
        ["--manifest", "m.json"],
        [],
    ],
)
def test_cli_rejects_invalid_mode_combinations(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        backup_offsite.main(argv)
    assert raised.value.code == 2


# Fetch / list / restore: the read side of the offsite contract.
def test_latest_skips_newer_run_without_manifest_and_newer_failed_run(
    fake_s3, fake_cipher, backup_tree, tmp_path
) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    fake_s3.objects[f"{PREFIX}/{MIDDLE_RUN_ID}/{DB_ARTIFACT}.gpg"] = b"partial run"
    _seed_run(backup_dir, manifest, NEWEST_RUN_ID, status="failed")
    output = tmp_path / "fetched"

    result = backup_offsite.fetch_run(ENV, output, "latest")

    assert result["status"] == "ok", result["reason"]
    assert result["run_id"] == RUN_ID
    assert _load_json(output / MANIFEST_NAME)["run_id"] == RUN_ID
    assert MIDDLE_RUN_ID in result["reason"]
    assert NEWEST_RUN_ID in result["reason"]


def test_explicit_failed_run_is_fetched_with_allow_partial_note(fake_s3, fake_cipher, backup_tree, tmp_path) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, NEWEST_RUN_ID, status="failed")
    output = tmp_path / "fetched"

    result = backup_offsite.fetch_run(ENV, output, NEWEST_RUN_ID)

    assert result["status"] == "ok", result["reason"]
    assert "--allow-partial" in result["reason"]
    assert _load_json(output / MANIFEST_NAME)["status"] == "failed"


def test_fetch_restores_artifacts_with_private_modes(fake_s3, fake_cipher, backup_tree, tmp_path) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    output = tmp_path / "fetched"

    result = backup_offsite.fetch_run(ENV, output, RUN_ID)

    assert result["status"] == "ok", result["reason"]
    assert ENCRYPTION_KEY not in json.dumps(result)
    assert oct(output.stat().st_mode & 0o777) == "0o700"
    assert (output / DB_ARTIFACT).read_bytes() == (backup_dir / DB_ARTIFACT).read_bytes()
    assert (output / ENV_ARTIFACT).read_bytes() == (backup_dir / ENV_ARTIFACT).read_bytes()
    with tarfile.open(output / f"{CHROMA_ARTIFACT}.tar.gz", "r:gz") as archive:
        names = {str(PurePosixPath(name)) for name in archive.getnames()}
    assert "chroma.sqlite3" in names
    assert sorted(path.name for path in output.iterdir()) == sorted(
        [DB_ARTIFACT, f"{CHROMA_ARTIFACT}.tar.gz", ENV_ARTIFACT, MANIFEST_NAME]
    )
    for path in output.iterdir():
        assert oct(path.stat().st_mode & 0o777) == "0o600", path.name


def test_fetch_refuses_non_empty_output_dir_and_keeps_its_files(fake_s3, fake_cipher, backup_tree, tmp_path) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    output = tmp_path / "out"
    output.mkdir()
    (output / "keep.txt").write_text("keep", encoding="utf-8")

    result = backup_offsite.fetch_run(ENV, output, RUN_ID)

    assert result["status"] == "failed"
    assert "not empty" in result["reason"]
    assert sorted(path.name for path in output.iterdir()) == ["keep.txt"]
    assert fake_s3.downloads == []


def test_fetch_refuses_symlinked_output_dir(fake_s3, fake_cipher, backup_tree, tmp_path) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real, target_is_directory=True)

    result = backup_offsite.fetch_run(ENV, link, RUN_ID)

    assert result["status"] == "failed"
    assert list(real.iterdir()) == []


@pytest.mark.parametrize("artifact", ["../evil.db", "nested/evil.db", "back\\slash.db", "..", MANIFEST_NAME])
def test_fetch_refuses_unsafe_artifact_names_without_files(
    artifact: str, fake_s3, fake_cipher, backup_tree, tmp_path
) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    hostile = copy.deepcopy(manifest)
    hostile["run_id"] = RUN_ID
    hostile["files"]["env"]["artifact"] = artifact  # type: ignore[index]
    fake_s3.objects[f"{PREFIX}/{RUN_ID}/{MANIFEST_NAME}"] = json.dumps(hostile).encode("utf-8")
    output = tmp_path / "out"

    result = backup_offsite.fetch_run(ENV, output, RUN_ID)

    assert result["status"] == "failed"
    assert "unsafe" in result["reason"]
    assert not output.exists()
    assert fake_s3.downloads == [f"{PREFIX}/{RUN_ID}/{MANIFEST_NAME}"], "only the manifest may be read"


def test_fetch_refuses_missing_object_and_removes_partial_output(fake_s3, fake_cipher, backup_tree, tmp_path) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    del fake_s3.objects[f"{PREFIX}/{RUN_ID}/{CHROMA_ARTIFACT}.tar.gz.gpg"]
    output = tmp_path / "out"

    result = backup_offsite.fetch_run(ENV, output, RUN_ID)

    assert result["status"] == "failed"
    assert "missing object" in result["reason"]
    assert not output.exists()


def test_interrupted_fetch_removes_decrypted_files(fake_s3, fake_cipher, backup_tree, tmp_path, monkeypatch) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    download = fake_s3.download_file

    def interrupt_on_chroma(bucket: str, key: str, filename: str) -> None:
        if CHROMA_ARTIFACT in key:
            raise KeyboardInterrupt
        download(bucket, key, filename)

    monkeypatch.setattr(fake_s3, "download_file", interrupt_on_chroma)
    output = tmp_path / "out"

    with pytest.raises(KeyboardInterrupt):
        backup_offsite.fetch_run(ENV, output, RUN_ID)

    assert not output.exists()


def test_fetch_refuses_manifest_with_wrong_run_id(fake_s3, fake_cipher, backup_tree, tmp_path) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    fake_s3.objects[f"{PREFIX}/{OLDER_RUN_ID}/{MANIFEST_NAME}"] = fake_s3.objects[f"{PREFIX}/{RUN_ID}/{MANIFEST_NAME}"]
    output = tmp_path / "out"

    result = backup_offsite.fetch_run(ENV, output, OLDER_RUN_ID)

    assert result["status"] == "failed"
    assert "does not match" in result["reason"]
    assert not output.exists()


def test_fetch_rejects_malformed_run_id(fake_s3, tmp_path) -> None:
    output = tmp_path / "out"
    result = backup_offsite.fetch_run(ENV, output, "../etc")
    assert result["status"] == "failed"
    assert not output.exists()


def test_fetch_without_enabled_switch_via_environment(
    monkeypatch, capsys, tmp_path, fake_s3, fake_cipher, backup_tree, deps_present
) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("R2_BACKUP_ENABLED", "false")
    output = tmp_path / "out"

    exit_code = backup_offsite.main(["--fetch", "latest", "--output-dir", str(output)])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["run_id"] == RUN_ID
    assert (output / MANIFEST_NAME).is_file()


def test_fetch_without_enabled_switch_via_env_file(
    capsys, tmp_path, clean_offsite_environ, fake_s3, fake_cipher, backup_tree, deps_present
) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    env_file = _write_env_file(tmp_path / "offsite.env", {**ENV, "R2_BACKUP_ENABLED": "false"})
    output = tmp_path / "out"

    exit_code = backup_offsite.main(["--fetch", RUN_ID, "--output-dir", str(output), "--env-file", str(env_file)])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert (output / DB_ARTIFACT).is_file()


def test_fetch_with_missing_gpg_exits_1_and_creates_nothing(
    monkeypatch, capsys, tmp_path, fake_s3, backup_tree
) -> None:
    monkeypatch.setattr(backup_offsite, "_missing_dependencies", lambda **_kwargs: ["gpg binary"])
    output = tmp_path / "out"

    exit_code = backup_offsite.main(["--fetch", RUN_ID, "--output-dir", str(output)])

    assert exit_code == 1
    assert json.loads(capsys.readouterr().out)["status"] == "failed"
    assert not output.exists()


def test_list_runs_newest_first_with_manifest_flag(
    capsys, tmp_path, fake_s3, fake_cipher, backup_tree, deps_present, clean_offsite_environ
) -> None:
    backup_dir, manifest = backup_tree
    _seed_run(backup_dir, manifest, RUN_ID)
    fake_s3.objects[f"{PREFIX}/{NEWEST_RUN_ID}/{DB_ARTIFACT}.gpg"] = b"partial"
    env_file = _write_env_file(tmp_path / "offsite.env", ENV)

    exit_code = backup_offsite.main(["--list-runs", "--env-file", str(env_file)])

    assert exit_code == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing == [
        {"run_id": NEWEST_RUN_ID, "objects": 1, "has_manifest": False},
        {"run_id": RUN_ID, "objects": 4, "has_manifest": True},
    ]


def test_list_runs_without_configuration_fails(capsys, tmp_path, clean_offsite_environ, deps_present) -> None:
    env_file = _write_env_file(tmp_path / "offsite.env", {})

    exit_code = backup_offsite.main(["--list-runs", "--env-file", str(env_file)])

    assert exit_code == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "failed"
    assert "R2_" in result["reason"]


def test_key_is_never_in_command_arguments_or_output(
    monkeypatch, capsys, tmp_path, fake_s3, backup_tree, deps_present
) -> None:
    backup_dir, manifest = backup_tree
    recorded: list[list[str]] = []
    real_run = subprocess.run

    def recording_run(args, *positional, **keyword):
        recorded.append([str(item) for item in args])
        return real_run(args, *positional, **keyword)

    monkeypatch.setattr(backup_offsite.subprocess, "run", recording_run)
    monkeypatch.setattr(backup_offsite, "_gpg_encrypt", _fake_gpg_encrypt)
    monkeypatch.setattr(backup_offsite, "_gpg_decrypt", _fake_gpg_decrypt)
    _seed_run(backup_dir, manifest, RUN_ID)
    output = tmp_path / "out"
    env_file = _write_env_file(tmp_path / "offsite.env", ENV)

    exit_code = backup_offsite.main(["--fetch", RUN_ID, "--output-dir", str(output), "--env-file", str(env_file)])

    captured = capsys.readouterr()
    assert exit_code == 0
    assert ENCRYPTION_KEY not in captured.out
    assert ENCRYPTION_KEY not in captured.err
    assert all(ENCRYPTION_KEY not in " ".join(argv) for argv in recorded)


@pytest.mark.parametrize("cipher", ["fake", pytest.param("gpg", marks=GPG_MISSING)])
def test_backup_fetch_restore_round_trip(
    cipher: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if cipher == "fake":
        monkeypatch.setattr(backup_offsite, "_gpg_encrypt", _fake_gpg_encrypt)
        monkeypatch.setattr(backup_offsite, "_gpg_decrypt", _fake_gpg_decrypt)
    for key in ENV:
        monkeypatch.delenv(key, raising=False)
    fake = FakeS3()
    monkeypatch.setattr(backup_offsite, "_s3_client", lambda config: fake)
    recorded: list[list[str]] = []
    real_run = subprocess.run

    def recording_run(args, *positional, **keyword):
        recorded.append([str(item) for item in args])
        return real_run(args, *positional, **keyword)

    monkeypatch.setattr(backup_offsite.subprocess, "run", recording_run)

    config_path, backup_dir = build_fixture(tmp_path)
    root = tmp_path / "host"
    env_file = root / "prod.env"
    env_file.write_text(
        "SECRET_KEY=test-secret\nCREDENTIAL_MASTER_KEY=test-master-key\n"
        + "".join(f"{key}={value}\n" for key, value in ENV.items()),
        encoding="utf-8",
    )
    source_file = root / "volumes" / "chroma_data" / "_data" / "segment-a" / "data_level0.bin"
    expected = source_file.read_bytes()
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["offsite"] = True
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    assert backup_run.main(["--config", str(config_path)]) == 0
    latest = _load_json(backup_dir / "latest.json")
    assert latest["offsite"]["status"] == "ok", latest["offsite"]
    chroma_artifact = latest["directories"]["chroma"]["artifact"]
    shutil.rmtree(backup_dir)

    fetched = tmp_path / "fetched"
    assert backup_offsite.main(["--fetch", "latest", "--output-dir", str(fetched), "--env-file", str(env_file)]) == 0
    restored = tmp_path / "restored"
    assert restore_backup.main(["--manifest", str(fetched / MANIFEST_NAME), "--output-dir", str(restored)]) == 0
    assert (restored / chroma_artifact / "segment-a" / "data_level0.bin").read_bytes() == expected

    captured = capsys.readouterr()
    assert ENCRYPTION_KEY not in captured.out
    assert ENCRYPTION_KEY not in captured.err
    assert all(ENCRYPTION_KEY not in " ".join(argv) for argv in recorded)
