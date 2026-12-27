#!/usr/bin/env python3
"""Nightly backup orchestrator for the Sightline Docker deployment.

This script replaces the shell-only ``deploy/backup.sh`` logic (which silently
fell back to a WAL-unsafe ``cp`` and could not produce a verifiable manifest).
It runs on the production host as root from the 03:00 UTC cron entry and:

1. takes online SQLite backups (``Connection.backup`` — WAL-safe) of every live
   state store, including ``obs.db`` and the Proposal state that the old job
   never covered;
2. snapshots the Chroma volume and output volume, plus the production ``.env``,
   Firebase service account and BYOK key material where present;
3. writes a checksummed JSON manifest (``manifest_<run_id>.json`` + a
   ``latest.json`` pointer) that the restore tool, alerting and deploy gates
   consume;
4. applies per-family retention (the old shared ``reliefweb_`` glob is split so
   corpus DB snapshots and Chroma snapshots no longer share a 14-slot budget);
5. hands the manifest to the encrypted offsite uploader when configured.

Design contract: ``audit/A03/REMEDIATION_DESIGN.md``. The manifest schema is
intentionally stable; change it only with a schema bump and consumer updates.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import gzip
import hashlib
import inspect
import json
import os
import shutil
import sqlite3
import sys
import tarfile
import time
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
GIB = 1024**3
DEFAULT_BACKUP_DIR = "/opt/reliefagent/backups"
DEFAULT_VOL_ROOT = "/var/lib/docker/volumes"
DEFAULT_ENV_FILE = "/opt/reliefagent/data/.env"
DEFAULT_FIREBASE_SA = "/opt/reliefagent/data/firebase-service-account.json"
DEFAULT_KEEP = 14
DEFAULT_MANIFEST_KEEP = 90
DEFAULT_MIN_FREE = 4 * GIB
DEFAULT_GZIP_AFTER_DAYS = 1
LOCK_TIMEOUT_SECONDS = 600


class BackupError(RuntimeError):
    """Raised for configuration/preflight failures (exit code 2)."""


@dataclass(frozen=True)
class DbStore:
    family: str
    filename: str
    required: bool = True
    tables: tuple[str, ...] = ()


@dataclass(frozen=True)
class FileStore:
    family: str
    source_key: str
    artifact_prefix: str
    suffix: str
    required: bool
    mode: int = 0o600


@dataclass(frozen=True)
class DirStore:
    family: str
    source_key: str
    artifact_prefix: str
    required: bool
    tar: bool


# Live state stores. Every one must be recoverable; a missing required source is
# a failed run (loudly), not a skipped family.
DB_STORES: tuple[DbStore, ...] = (
    DbStore("reliefweb", "reliefweb.db", True, ("reports", "chunks", "document_pages", "visual_units")),
    DbStore("chats", "chats.db", True, ("users", "chats", "chat_messages", "events", "rate_limits", "page_views")),
    DbStore("errors", "errors.db", True, ("error_events", "error_stats_minute", "alert_state")),
    DbStore("growth", "growth.db", True, ("leads", "access_requests", "subscribers", "gsc_snapshots", "gsc_rows")),
    DbStore("indicators", "indicators.db", True, ("indicator_points",)),
    DbStore("obs", "obs.db", True, ("turns", "tool_calls", "feedback", "eval_scores", "human_labels")),
    DbStore("proposal", "proposal.db", True, ("proposals", "proposal_v2_setups")),
    DbStore("mcp_oauth", "mcp_oauth.db", True, ("oauth_clients", "oauth_tokens", "api_keys")),
    DbStore("mcp_events", "mcp_events.db", True, ("mcp_events", "mcp_quota_daily", "mcp_user_tiers")),
)

FILE_STORES: tuple[FileStore, ...] = (
    FileStore("env", "env_file", "env", "", False),
    FileStore("firebase_sa", "firebase_sa_path", "firebase_sa", "", False),
    FileStore("proposal_usage", "proposal_usage_path", "proposal_usage", ".jsonl", False),
    FileStore("ingest_status", "ingest_status_path", "ingest_status", ".json", False),
    FileStore("last_daily_run", "last_daily_run_path", ".last_daily_run", "", False),
    FileStore("credential_master_key", "credential_master_key_path", "credential_master_key", "", False),
)

DIR_STORES: tuple[DirStore, ...] = (
    DirStore("chroma", "chroma_dir", "reliefweb_chroma", False, False),
    DirStore("output", "output_dir", "output", False, True),
    DirStore("proposal_donors", "proposal_donors_dir", "proposal_donors", False, True),
    DirStore("eval", "eval_dir", "eval", False, True),
)

# Per-family retention patterns. Corpus DB snapshots and Chroma snapshots are
# deliberately separate families (the old shared `reliefweb_` glob capped them
# together and silently kept only ~6 corpus snapshots).
RETENTION_FAMILIES: dict[str, tuple[str, ...]] = {
    "reliefweb": ("reliefweb_*.db", "reliefweb_*.db.gz"),
    "chroma": ("reliefweb_chroma_*",),
    "chats": ("chats_*.db", "chats_*.db.gz"),
    "errors": ("errors_*.db", "errors_*.db.gz"),
    "growth": ("growth_*.db", "growth_*.db.gz"),
    "indicators": ("indicators_*.db", "indicators_*.db.gz"),
    "obs": ("obs_*.db", "obs_*.db.gz"),
    "proposal": ("proposal_*.db", "proposal_*.db.gz"),
    "mcp_oauth": ("mcp_oauth_*.db", "mcp_oauth_*.db.gz"),
    "mcp_events": ("mcp_events_*.db", "mcp_events_*.db.gz"),
    "output": ("output_*.tar.gz",),
    "env": ("env_*",),
    "firebase_sa": ("firebase_sa_*",),
    "proposal_extra": ("proposal_donors_*.tar.gz", "proposal_usage_*.jsonl"),
    "small": (
        "ingest_status_*.json",
        ".last_daily_run_*",
        "eval_*.tar.gz",
        "credential_master_key_*",
        "byok_master_key_*",  # legacy family from the pre-manifest backup script
    ),
}


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y%m%d_%H%M")


def run_id_for(moment: datetime) -> str:
    return moment.strftime("%Y%m%dT%H%M%SZ")


def log(message: str) -> None:
    print(message, flush=True)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_tree(root: Path) -> str:
    """Deterministic hash of a directory tree (sorted relative paths + content)."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode())
        digest.update(b"\0")
        digest.update(sha256_file(path).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def write_json_atomic(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=False) + "\n", encoding="utf-8")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def touch_now(path: Path) -> None:
    """Stamp a freshly produced artifact with the backup time (retention age)."""
    now = time.time()
    with contextlib.suppress(OSError):
        os.utime(path, (now, now))


def secure_tree(root: Path) -> None:
    """Backup artifacts contain PII/secrets: restrict dirs to 700 and files to 600."""
    with contextlib.suppress(OSError):
        os.chmod(root, 0o700)
    for path in root.rglob("*"):
        try:
            os.chmod(path, 0o700 if path.is_dir() else 0o600)
        except OSError:
            continue


def parse_env_file(path: Path) -> dict[str, str]:
    """Minimal dotenv parser (KEY=VALUE, optional quotes, comments). No expansion."""
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


@dataclass
class BackupConfig:
    """Resolved paths/settings for one backup run.

    Defaults come from environment variables; a JSON config file (tests, ops
    overrides) can replace any field. ``volumes_root`` plus the directory layout
    is the normal production path.
    """

    volumes_root: Path = Path(os.getenv("VOL_ROOT", DEFAULT_VOL_ROOT))
    data_dir: Path = Path(os.getenv("BACKUP_DATA_DIR", "")) if os.getenv("BACKUP_DATA_DIR") else Path()
    mcp_state_dir: Path = Path(os.getenv("BACKUP_MCP_STATE_DIR", "")) if os.getenv("BACKUP_MCP_STATE_DIR") else Path()
    chroma_dir: Path = Path(os.getenv("BACKUP_CHROMA_DIR", "")) if os.getenv("BACKUP_CHROMA_DIR") else Path()
    output_dir: Path = Path(os.getenv("BACKUP_OUTPUT_DIR", "")) if os.getenv("BACKUP_OUTPUT_DIR") else Path()
    backup_dir: Path = Path(os.getenv("BACKUP_DIR", DEFAULT_BACKUP_DIR))
    proposal_donors_dir: Path = Path()
    eval_dir: Path = Path()
    env_file: Path = Path(os.getenv("BACKUP_ENV_FILE", DEFAULT_ENV_FILE))
    firebase_sa_path: Path = Path(os.getenv("BACKUP_FIREBASE_SA", DEFAULT_FIREBASE_SA))
    proposal_usage_path: Path = Path()
    ingest_status_path: Path = Path()
    last_daily_run_path: Path = Path()
    credential_master_key_path: Path = Path()
    keep: int = int(os.getenv("BACKUP_KEEP", str(DEFAULT_KEEP)))
    manifest_keep: int = int(os.getenv("BACKUP_MANIFEST_KEEP", str(DEFAULT_MANIFEST_KEEP)))
    gzip_after_days: int = int(os.getenv("BACKUP_GZIP_AFTER_DAYS", str(DEFAULT_GZIP_AFTER_DAYS)))
    min_free_bytes: int = int(os.getenv("BACKUP_MIN_FREE_BYTES", str(DEFAULT_MIN_FREE)))
    offsite: bool = os.getenv("BACKUP_OFFSITE", "true").lower() == "true"

    def __post_init__(self) -> None:
        vol = Path(self.volumes_root)
        if not self.data_dir or str(self.data_dir) in {"", "."}:
            self.data_dir = vol / "reliefweb_db" / "_data"
        if not self.mcp_state_dir or str(self.mcp_state_dir) in {"", "."}:
            self.mcp_state_dir = vol / "mcp_state" / "_data"
        if not self.chroma_dir or str(self.chroma_dir) in {"", "."}:
            self.chroma_dir = vol / "chroma_data" / "_data"
        if not self.output_dir or str(self.output_dir) in {"", "."}:
            self.output_dir = vol / "output_data" / "_data"
        if not self.proposal_donors_dir or str(self.proposal_donors_dir) in {"", "."}:
            self.proposal_donors_dir = self.data_dir / "proposal_donors"
        if not self.eval_dir or str(self.eval_dir) in {"", "."}:
            self.eval_dir = self.data_dir / "eval"
        if not self.proposal_usage_path or str(self.proposal_usage_path) in {"", "."}:
            self.proposal_usage_path = self.data_dir / "proposal_usage.jsonl"
        if not self.ingest_status_path or str(self.ingest_status_path) in {"", "."}:
            self.ingest_status_path = self.data_dir / "ingest_status.json"
        if not self.last_daily_run_path or str(self.last_daily_run_path) in {"", "."}:
            self.last_daily_run_path = self.data_dir / ".last_daily_run"
        if not self.credential_master_key_path or str(self.credential_master_key_path) in {"", "."}:
            self.credential_master_key_path = self.data_dir / "credential_master.key"

    @classmethod
    def load(cls, config_path: Path | None = None, backup_dir: Path | None = None) -> BackupConfig:
        config = cls()
        if config_path is not None:
            try:
                payload = json.loads(Path(config_path).read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise BackupError(f"cannot read config {config_path}: {exc}") from exc
            if not isinstance(payload, dict):
                raise BackupError("config file must contain a JSON object")
            path_fields = {
                f.name
                for f in fields(cls)
                if str(f.type).endswith("Path") or f.name.endswith(("_dir", "_path", "file"))
            }
            for key, value in payload.items():
                if key not in {f.name for f in fields(cls)}:
                    raise BackupError(f"unknown config key: {key}")
                if key in path_fields:
                    setattr(config, key, Path(value))
                elif key in {"offsite"}:
                    setattr(config, key, bool(value))
                else:
                    setattr(config, key, int(value))
            config.__post_init__()
        if backup_dir is not None:
            config.backup_dir = Path(backup_dir)
        if config.keep < 1 or config.manifest_keep < 1:
            raise BackupError("keep/manifest_keep must be >= 1")
        if config.min_free_bytes < 0:
            raise BackupError("min_free_bytes must be >= 0")
        return config


def source_map(config: BackupConfig) -> dict[str, Path]:
    return {
        "data_dir": config.data_dir,
        "mcp_state_dir": config.mcp_state_dir,
        "chroma_dir": config.chroma_dir,
        "output_dir": config.output_dir,
        "env_file": config.env_file,
        "firebase_sa_path": config.firebase_sa_path,
        "proposal_donors_dir": config.proposal_donors_dir,
        "eval_dir": config.eval_dir,
        "proposal_usage_path": config.proposal_usage_path,
        "ingest_status_path": config.ingest_status_path,
        "last_daily_run_path": config.last_daily_run_path,
        "credential_master_key_path": config.credential_master_key_path,
    }


def resolve_source(store: DbStore | FileStore | DirStore, sources: dict[str, Path]) -> Path:
    if isinstance(store, DbStore):
        base = sources["mcp_state_dir"] if store.family in {"mcp_oauth", "mcp_events"} else sources["data_dir"]
        return base / store.filename
    return sources[store.source_key]


@contextlib.contextmanager
def run_lock(backup_dir: Path, timeout_seconds: int = LOCK_TIMEOUT_SECONDS):
    backup_dir.mkdir(parents=True, exist_ok=True)
    lock_path = backup_dir / ".backup.lock"
    handle = lock_path.open("a+", encoding="utf-8")
    deadline = time.monotonic() + timeout_seconds
    try:
        while True:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise BackupError(f"another backup run holds {lock_path} (waited {timeout_seconds}s)")
                time.sleep(2)
        handle.seek(0)
        handle.truncate()
        handle.write(f"pid={os.getpid()} started={iso(utcnow())}\n")
        handle.flush()
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def check_disk(config: BackupConfig) -> dict[str, int]:
    usage = shutil.disk_usage(config.backup_dir)
    if usage.free < config.min_free_bytes:
        raise BackupError(
            f"insufficient disk space in {config.backup_dir}: {usage.free} B free, "
            f"minimum {config.min_free_bytes} B — backup aborted before writing"
        )
    return {"free_bytes_before": usage.free, "min_free_bytes": config.min_free_bytes}


def remove_sqlite_sidecars(path: Path) -> None:
    """Drop -wal/-shm left by validation connections (artifacts are plain .db files)."""
    for suffix in ("-wal", "-shm"):
        sidecar = path.with_name(path.name + suffix)
        with contextlib.suppress(OSError):
            sidecar.unlink()


def count_rows(conn: sqlite3.Connection, tables: tuple[str, ...]) -> dict[str, int]:
    existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    counts: dict[str, int] = {}
    for table in tables:
        if table not in existing:
            continue
        try:
            counts[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        except sqlite3.Error:
            continue
    return counts


def backup_sqlite(store: DbStore, source: Path, backup_dir: Path, moment: datetime) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "artifact": f"{store.family}_{stamp(moment)}.db",
        "source": str(source),
        "method": "sqlite-backup",
        "required": store.required,
        "status": "failed",
    }
    destination = backup_dir / entry["artifact"]
    try:
        source_uri = f"file:{source}?mode=ro"
        reader = sqlite3.connect(source_uri, uri=True, timeout=60)
        try:
            writer = sqlite3.connect(destination, timeout=60)
            try:
                reader.backup(writer)
                writer.commit()
                integrity = writer.execute("PRAGMA integrity_check").fetchone()[0]
            finally:
                writer.close()
        finally:
            reader.close()
        os.chmod(destination, 0o600)
        entry["bytes"] = destination.stat().st_size
        entry["sha256"] = sha256_file(destination)
        entry["integrity"] = "ok" if integrity == "ok" else f"failed: {integrity}"
        if integrity != "ok":
            entry["error"] = f"integrity_check returned {integrity}"
            return entry
        checker = sqlite3.connect(f"file:{destination}?mode=ro&immutable=1", uri=True, timeout=60)
        try:
            entry["rows"] = count_rows(checker, store.tables)
        finally:
            checker.close()
            remove_sqlite_sidecars(destination)
        entry["status"] = "ok"
    except (OSError, sqlite3.Error) as exc:
        entry["error"] = f"{type(exc).__name__}: {exc}"
        with contextlib.suppress(OSError):
            destination.unlink()
        remove_sqlite_sidecars(destination)
    return entry


def copy_file_entry(
    family: str,
    source: Path,
    artifact: str,
    backup_dir: Path,
    required: bool,
    mode: int = 0o600,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "artifact": artifact,
        "source": str(source),
        "method": "copy",
        "required": required,
        "status": "failed",
    }
    if not source.exists():
        entry["status"] = "skipped"
        entry["error"] = "source missing"
        return entry
    destination = backup_dir / artifact
    try:
        shutil.copy2(source, destination)
        os.chmod(destination, mode)
        touch_now(destination)
        entry["bytes"] = destination.stat().st_size
        entry["sha256"] = sha256_file(destination)
        entry["status"] = "ok"
    except OSError as exc:
        entry["error"] = f"{type(exc).__name__}: {exc}"
        with contextlib.suppress(OSError):
            destination.unlink()
    return entry


def copy_directory_entry(
    family: str,
    source: Path,
    artifact: str,
    backup_dir: Path,
    required: bool,
    tar: bool,
    moment: datetime,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "artifact": artifact,
        "source": str(source),
        "method": "tar" if tar else "dir-copy",
        "required": required,
        "status": "failed",
    }
    if not source.exists():
        entry["status"] = "skipped"
        entry["error"] = "source missing"
        return entry
    destination = backup_dir / artifact
    try:
        if tar:
            archive = destination
            with tarfile.open(archive, "w:gz") as handle:
                handle.add(source, arcname=".")
            os.chmod(archive, 0o600)
            entry["artifact"] = archive.name
            entry["bytes"] = archive.stat().st_size
            entry["sha256"] = sha256_file(archive)
        else:
            if destination.exists():
                shutil.rmtree(destination)
            shutil.copytree(source, destination)
            touch_now(destination)
            secure_tree(destination)
            entry["files"] = sum(1 for path in destination.rglob("*") if path.is_file())
            entry["bytes"] = sum(path.stat().st_size for path in destination.rglob("*") if path.is_file())
            entry["sha256"] = sha256_tree(destination)
        entry["status"] = "ok"
    except (OSError, tarfile.TarError) as exc:
        entry["error"] = f"{type(exc).__name__}: {exc}"
        with contextlib.suppress(OSError):
            if destination.is_dir():
                shutil.rmtree(destination)
            else:
                destination.unlink()
    _ = moment
    return entry


def gzip_artifact(path: Path) -> Path:
    target = path.with_name(path.name + ".gz")
    original_mtime = path.stat().st_mtime
    with path.open("rb") as source, gzip.open(target, "wb", compresslevel=6) as destination:
        shutil.copyfileobj(source, destination, length=1024 * 1024)
    os.chmod(target, 0o600)
    # Preserve the artifact's age so retention keeps the right snapshots: a
    # fresh mtime on the compressed copy would make old artifacts look newest.
    os.utime(target, (original_mtime, original_mtime))
    path.unlink()
    return target


def convert_old_artifacts(config: BackupConfig, now: datetime, protect: set[str] | None = None) -> list[dict[str, Any]]:
    """Compress artifacts older than ``gzip_after_days`` (plain DBs) and tar old Chroma dirs.

    ``protect`` holds the current run's artifact names: they must never be
    converted in the run that created them (a fresh Chroma directory inherits the
    source volume's old mtime before it is stamped, and converting it would leave
    the manifest pointing at a removed path).
    """
    protect = protect or set()
    actions: list[dict[str, Any]] = []
    cutoff = now.timestamp() - config.gzip_after_days * 86400
    backup_dir = config.backup_dir
    for pattern in RETENTION_FAMILIES["reliefweb"]:
        for path in backup_dir.glob(pattern):
            if path.name in protect:
                continue
            if path.is_file() and path.suffix == ".db" and path.stat().st_mtime < cutoff:
                try:
                    actions.append({"action": "gzip", "artifact": path.name, "result": gzip_artifact(path).name})
                except OSError as exc:
                    actions.append({"action": "gzip", "artifact": path.name, "error": str(exc)})
    for family in ("chats", "errors", "growth", "indicators", "obs", "proposal", "mcp_oauth", "mcp_events"):
        for pattern in RETENTION_FAMILIES[family]:
            for path in backup_dir.glob(pattern):
                if path.name in protect:
                    continue
                if path.is_file() and path.suffix == ".db" and path.stat().st_mtime < cutoff:
                    try:
                        actions.append({"action": "gzip", "artifact": path.name, "result": gzip_artifact(path).name})
                    except OSError as exc:
                        actions.append({"action": "gzip", "artifact": path.name, "error": str(exc)})
    for path in backup_dir.glob("reliefweb_chroma_*"):
        if path.name in protect:
            continue
        if path.is_dir() and path.stat().st_mtime < cutoff:
            archive = backup_dir / f"{path.name}.tar.gz"
            original_mtime = path.stat().st_mtime
            try:
                with tarfile.open(archive, "w:gz") as handle:
                    handle.add(path, arcname=".")
                os.chmod(archive, 0o600)
                os.utime(archive, (original_mtime, original_mtime))
                shutil.rmtree(path)
                actions.append({"action": "tar", "artifact": path.name, "result": archive.name})
            except (OSError, tarfile.TarError) as exc:
                actions.append({"action": "tar", "artifact": path.name, "error": str(exc)})
    return actions


def _artifact_mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def prune_families(config: BackupConfig, protect: set[str] | None = None) -> dict[str, Any]:
    """Keep the newest ``keep`` entries per family (manifests use manifest_keep).

    ``protect`` (current-run artifact names) is never deleted: retention age is
    artifact-creation time, and a current-run copy must survive even when its
    source file carries an old mtime.
    """
    protect = protect or set()
    backup_dir = config.backup_dir
    kept: dict[str, int] = {}
    deleted: list[str] = []
    errors: list[str] = []
    for family, patterns in RETENTION_FAMILIES.items():
        entries: dict[Path, None] = {}
        for pattern in patterns:
            for path in backup_dir.glob(pattern):
                if path.name in {"latest.json", ".backup.lock"}:
                    continue
                entries[path] = None
        ordered = sorted(entries, key=lambda path: (_artifact_mtime(path), path.name), reverse=True)
        limit = config.keep
        kept[family] = min(len(ordered), limit)
        for path in ordered[limit:]:
            if path.name in protect:
                continue
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
                deleted.append(path.name)
            except OSError as exc:
                errors.append(f"{path.name}: {exc}")
    manifests = sorted(
        backup_dir.glob("manifest_*.json"), key=lambda path: (path.stat().st_mtime, path.name), reverse=True
    )
    kept["manifests"] = min(len(manifests), config.manifest_keep)
    for path in manifests[config.manifest_keep :]:
        try:
            path.unlink()
            deleted.append(path.name)
        except OSError as exc:
            errors.append(f"{path.name}: {exc}")
    return {"deleted": deleted, "kept": kept, "errors": errors}


def load_offsite_uploader():
    """Import the uploader lazily so a broken offsite path can never break local backups.

    The backup runs from the host deploy directory where ``backup_run.py`` and
    ``backup_offsite.py`` sit side by side (no package parent), while tests import
    ``scripts.backup_run``; support both layouts.
    """
    try:
        from scripts.backup_offsite import upload_manifest  # noqa: PLC0415
    except ImportError:
        from backup_offsite import upload_manifest  # noqa: PLC0415

    return upload_manifest


def run_offsite(config: BackupConfig, manifest_path: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    env = {**parse_env_file(config.env_file), **os.environ}
    if not config.offsite:
        return {"status": "skipped", "reason": "offsite disabled by config", "objects": [], "bytes_uploaded": 0}
    if env.get("R2_BACKUP_ENABLED", "").lower() != "true":
        return {
            "status": "not_configured",
            "reason": "R2_BACKUP_ENABLED is not true",
            "objects": [],
            "bytes_uploaded": 0,
        }
    if not env.get("BACKUP_ENCRYPTION_KEY"):
        return {
            "status": "not_configured",
            "reason": "BACKUP_ENCRYPTION_KEY is missing",
            "objects": [],
            "bytes_uploaded": 0,
        }
    try:
        uploader = load_offsite_uploader()
        parameters = inspect.signature(uploader).parameters
        kwargs = {"prune": True} if "prune" in parameters else {}
        return uploader(manifest, config.backup_dir, env, **kwargs)
    except Exception as exc:  # noqa: BLE001 — offsite failure must be reported, not crash the job
        return {"status": "failed", "reason": f"{type(exc).__name__}: {exc}", "objects": [], "bytes_uploaded": 0}


def build_manifest_entries(config: BackupConfig, moment: datetime) -> tuple[dict, dict, dict, list[dict]]:
    sources = source_map(config)
    stores: dict[str, dict[str, Any]] = {}
    directories: dict[str, dict[str, Any]] = {}
    files: dict[str, dict[str, Any]] = {}
    failures: list[dict[str, Any]] = []
    for store in DB_STORES:
        source = resolve_source(store, sources)
        if not source.exists():
            entry = {
                "artifact": f"{store.family}_{stamp(moment)}.db",
                "source": str(source),
                "method": "sqlite-backup",
                "required": store.required,
                "status": "skipped",
                "error": "source missing",
            }
        else:
            entry = backup_sqlite(store, source, config.backup_dir, moment)
        stores[store.family] = entry
        if entry["status"] != "ok":
            failures.append({"store": store.family, "stage": "backup", "error": entry.get("error", entry["status"])})
    for store in FILE_STORES:
        source = sources[store.source_key]
        artifact = f"{store.artifact_prefix}_{stamp(moment)}{store.suffix}"
        entry = copy_file_entry(store.family, source, artifact, config.backup_dir, store.required, store.mode)
        if entry["status"] == "skipped" and store.family == "credential_master_key":
            entry["status"] = "not_applicable"
            entry["error"] = "file absent; key material is CREDENTIAL_MASTER_KEY in the backed-up .env"
        files[store.family] = entry
        if entry["status"] not in {"ok", "not_applicable"}:
            failures.append({"store": store.family, "stage": "backup", "error": entry.get("error", entry["status"])})
    for store in DIR_STORES:
        source = sources[store.source_key]
        artifact = (
            f"{store.artifact_prefix}_{stamp(moment)}.tar.gz"
            if store.tar
            else f"{store.artifact_prefix}_{stamp(moment)}"
        )
        entry = copy_directory_entry(
            store.family, source, artifact, config.backup_dir, store.required, store.tar, moment
        )
        directories[store.family] = entry
        if entry["status"] != "ok":
            failures.append({"store": store.family, "stage": "backup", "error": entry.get("error", entry["status"])})
    return stores, directories, files, failures


def required_failed(stores: dict, directories: dict, files: dict) -> bool:
    for group in (stores, directories, files):
        for entry in group.values():
            if entry.get("required") and entry.get("status") != "ok":
                return True
    return False


def summarize(manifest: dict[str, Any]) -> str:
    lines = [
        f"[{manifest['run_id']}] status={manifest['status']} duration={manifest['duration_seconds']}s",
    ]
    for family, entry in {**manifest["stores"], **manifest["directories"], **manifest["files"]}.items():
        if entry.get("status") != "ok":
            lines.append(f"  {family:<22} {entry.get('status'):<13} {entry.get('error', '')}")
    if manifest["failures"]:
        lines.append(f"  failures: {len(manifest['failures'])}")
    if manifest["retention"]["deleted"]:
        lines.append(f"  retention removed: {len(manifest['retention']['deleted'])} artifacts")
    if manifest["retention"]["errors"]:
        lines.append(f"  retention errors: {manifest['retention']['errors']}")
    lines.append(f"  offsite: {manifest['offsite']['status']} {manifest['offsite'].get('reason', '')}".rstrip())
    lines.append(f"  free bytes after: {manifest['disk']['free_bytes_after']}")
    return "\n".join(lines)


def _previous_offsite_state(latest_path: Path) -> dict[str, Any]:
    """``offsite_state`` from the previous latest.json.

    A missing, unreadable, non-JSON or older-format file yields no previous state
    (an empty dict), never an error.
    """
    try:
        payload = json.loads(latest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    state = payload.get("offsite_state") if isinstance(payload, dict) else None
    return state if isinstance(state, dict) else {}


def _is_iso_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _carried_last_success(value: object) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    run_id = value.get("run_id")
    finished_at = value.get("finished_at")
    if isinstance(run_id, str) and isinstance(finished_at, str):
        return {"run_id": run_id, "finished_at": finished_at}
    return None


def build_offsite_state(previous: dict[str, Any], enabled: bool, now_iso: str) -> dict[str, Any]:
    """Offsite state for this run.

    ``since`` is kept while offsite stays enabled, set to ``now_iso`` when it is
    newly enabled, and null while disabled. ``last_success`` is always carried
    forward; the caller updates it after a successful upload.
    """
    previous_since = previous.get("since")
    if not enabled:
        since = None
    elif previous.get("enabled") is True and _is_iso_timestamp(previous_since):
        since = previous_since
    else:
        since = now_iso
    return {
        "enabled": enabled,
        "since": since,
        "last_success": _carried_last_success(previous.get("last_success")),
    }


def run(config: BackupConfig) -> dict[str, Any]:
    started = utcnow()
    run_id = run_id_for(started)
    manifest_path = config.backup_dir / f"manifest_{run_id}.json"
    latest_path = config.backup_dir / "latest.json"
    merged_env = {**parse_env_file(config.env_file), **os.environ}
    os.umask(0o077)
    config.backup_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with contextlib.suppress(OSError):
        os.chmod(config.backup_dir, 0o700)

    with run_lock(config.backup_dir):
        disk = check_disk(config)
        log(f"[{run_id}] backup started; dir={config.backup_dir} free={disk['free_bytes_before']} B")
        stores, directories, files, failures = build_manifest_entries(config, started)

        protect = {
            str(entry.get("artifact"))
            for group in (stores, directories, files)
            for entry in group.values()
            if entry.get("artifact")
        }
        protect.add(manifest_path.name)
        retention_actions = convert_old_artifacts(config, started, protect)
        status = "failed" if required_failed(stores, directories, files) else "ok"
        if status == "ok" and failures:
            status = "warn"

        # Read the previous offsite state before the first latest.json write below.
        offsite_state = build_offsite_state(
            _previous_offsite_state(latest_path),
            enabled=merged_env.get("R2_BACKUP_ENABLED", "").lower() == "true",
            now_iso=iso(started),
        )

        finished = utcnow()
        manifest: dict[str, Any] = {
            "schema": SCHEMA_VERSION,
            "run_id": run_id,
            "started_at": iso(started),
            "finished_at": iso(finished),
            "duration_seconds": round((finished - started).total_seconds(), 1),
            "status": status,
            "host": os.uname().nodename,
            "release": os.getenv("RELEASE_SHA", "unknown"),
            "backup_dir": str(config.backup_dir),
            "disk": {**disk, "free_bytes_after": shutil.disk_usage(config.backup_dir).free},
            "stores": stores,
            "directories": directories,
            "files": files,
            "retention": {"deleted": [], "kept": {}, "errors": []},
            "offsite": {"status": "skipped", "reason": "not attempted", "objects": [], "bytes_uploaded": 0},
            "offsite_state": offsite_state,
            "failures": failures,
        }
        # Write the manifest first so a crash mid-retention still leaves a
        # consumable status (latest.json is the alert/restore entry point).
        write_json_atomic(manifest_path, manifest)
        write_json_atomic(latest_path, manifest)

        retention = prune_families(config, protect)
        retention["errors"].extend(
            f"{action.get('artifact')}: {action.get('error')}" for action in retention_actions if action.get("error")
        )
        manifest["retention"] = retention
        for error in retention["errors"]:
            manifest["failures"].append({"store": "retention", "stage": "retention", "error": error})
        if manifest["status"] != "failed" and retention["errors"]:
            manifest["status"] = "warn"
        manifest["finished_at"] = iso(utcnow())
        manifest["duration_seconds"] = round((utcnow() - started).total_seconds(), 1)
        manifest["disk"]["free_bytes_after"] = shutil.disk_usage(config.backup_dir).free
        write_json_atomic(manifest_path, manifest)
        write_json_atomic(latest_path, manifest)
        log(summarize(manifest))

        if config.offsite and merged_env.get("R2_BACKUP_ENABLED", "").lower() == "true":
            offsite = run_offsite(config, manifest_path, manifest)
            manifest["offsite"] = offsite
            if offsite["status"] == "ok" and manifest["status"] != "failed":
                offsite_state["last_success"] = {"run_id": run_id, "finished_at": iso(utcnow())}
            if offsite["status"] == "failed":
                manifest["status"] = "failed"
                if not any(item.get("stage") == "offsite" for item in manifest["failures"]):
                    manifest["failures"].append(
                        {"store": "offsite", "stage": "offsite", "error": offsite.get("reason", "failed")}
                    )
            elif offsite["status"] == "not_configured" and manifest["status"] == "ok":
                manifest["status"] = "warn"
            manifest["finished_at"] = iso(utcnow())
            manifest["duration_seconds"] = round((utcnow() - started).total_seconds(), 1)
            manifest["disk"]["free_bytes_after"] = shutil.disk_usage(config.backup_dir).free
            write_json_atomic(manifest_path, manifest)
            write_json_atomic(latest_path, manifest)

        if manifest["status"] == "failed":
            log(f"[{run_id}] Backup FAILED!")
        else:
            log(f"[{run_id}] Backup complete!")
        return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sightline nightly backup runner")
    parser.add_argument("--config", type=Path, default=None, help="JSON config override (tests/ops)")
    parser.add_argument("--backup-dir", type=Path, default=None, help="override backup directory")
    parser.add_argument("--no-offsite", action="store_true", help="skip the offsite upload step")
    parser.add_argument("--dry-run", action="store_true", help="print resolved paths/disk and exit")
    args = parser.parse_args(argv)

    try:
        config = BackupConfig.load(args.config, args.backup_dir)
    except BackupError as exc:
        log(f"backup config error: {exc}")
        return 2
    if args.no_offsite:
        config.offsite = False
    if args.dry_run:
        usage = shutil.disk_usage(config.backup_dir) if config.backup_dir.exists() else None
        log(
            json.dumps(
                {
                    "backup_dir": str(config.backup_dir),
                    "data_dir": str(config.data_dir),
                    "mcp_state_dir": str(config.mcp_state_dir),
                    "chroma_dir": str(config.chroma_dir),
                    "output_dir": str(config.output_dir),
                    "env_file": str(config.env_file),
                    "keep": config.keep,
                    "offsite": config.offsite,
                    "free_bytes": usage.free if usage else None,
                },
                indent=2,
            )
        )
        return 0
    try:
        manifest = run(config)
    except BackupError as exc:
        log(f"backup aborted: {exc}")
        return 2
    return 0 if manifest["status"] in {"ok", "warn"} else 1


if __name__ == "__main__":
    sys.exit(main())
