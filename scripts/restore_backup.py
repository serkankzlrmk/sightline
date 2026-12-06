#!/usr/bin/env python3
"""Verified restore of a Sightline nightly backup manifest.

The backup job (:mod:`scripts.backup_run`) writes a checksummed ``manifest_<run_id>.json``
(and a ``latest.json`` copy) next to its artifacts. This tool is the consumer side of
that contract (``audit/A03/REMEDIATION_DESIGN.md`` §4):

* **isolated restore (default, safe):** ``--manifest PATH --output-dir DIR`` verifies every
  artifact sha256 from the manifest *before* writing anything, then restores the selected
  SQLite stores, plain files (``.db``, ``.gz``, ``.json``, ``.jsonl``, env/key files),
  tar.gz directory snapshots and raw Chroma directory snapshots into ``DIR``. A
  ``restore_report.json`` and a short human summary are produced. Exit 0 = restore and
  post-restore validation OK, 1 = validation failure, 2 = checksum/usage/safety refusal.
* **verify-only:** ``--manifest PATH --verify-only`` re-hashes every artifact, including the
  deterministic tree hash + ``bytes``/``files`` metadata of age-converted directory
  snapshots, and runs ``PRAGMA integrity_check`` on SQLite artifacts without writing a
  restore; pass ``--output-dir`` as well to write the report file only.
* **live restore (guarded):** ``--manifest PATH --into-live DIR --confirm-live`` replaces
  the canonical live DB files in one data directory (e.g.
  ``/var/lib/docker/volumes/reliefweb_db/_data``) after a best-effort in-use check, and
  always writes a timestamped ``<db>.<timestamp>.pre-restore.bak`` copy before replacing.
  ``--replace`` is additionally required when the target DB already exists. The required
  container-stop/WAL-deletion steps are printed on refusal and on success.

Safety properties:
  * every manifest artifact sha256 is verified before any target is written;
  * unsafe/ambiguous artifact names are refused (basenames only, resolved under the
    manifest directory, no symlinks);
  * tar members must stay inside the extraction target (``filter="data"`` plus an explicit
    member-name/link-type validation);
  * restored files are mode 600, restored directories mode 700;
  * stale ``<db>-wal`` / ``<db>-shm`` sidecars are removed from the target before and
    after every restore (the verified WAL-replay hazard from the A03 audit);
  * no secrets are read/logged beyond copying the hashed artifact bytes; stdlib only.

Manifest contract (design §2): ``schema == 1``; ``stores`` / ``directories`` / ``files``
groups of entries with ``artifact``, ``status``, ``sha256``/``bytes`` (where meaningful),
``required``. Artifacts are basenames next to the manifest file. Directory entries may
name a directory (verified with the backup job's deterministic tree hash) or a
``.tar.gz`` archive (verified by file sha256). A manifest that still references a plain
``.db``/directory that the backup job later age-converted in place is still restorable:
``<artifact>.gz`` / ``<artifact>.tar.gz`` are accepted as fallbacks and the decompressed
content (or tree hash) is verified against the manifest.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import quote

SCHEMA_VERSION = 1
TOOL_NAME = "restore_backup.py"

# Table map from design §2 (row counts are reported when the table exists).
KNOWN_TABLES: tuple[str, ...] = (
    "reports",
    "chunks",
    "chats",
    "users",
    "chat_messages",
    "indicator_points",
    "mcp_events",
    "oauth_tokens",
    "error_events",
)

WAL_SUFFIXES: tuple[str, ...] = ("-wal", "-shm")
SQLITE_MAGIC = b"SQLite format 3\x00"

# Live cut-over steps printed for guarded live restores (drill procedure,
# docs/RESTORE_DRILL_A03.md §6).
LIVE_STEPS = """Required live cut-over steps:
  1. Stop the readers/writers first:
       docker stop sightline-mcp sightline-daily-ingest sightline
  2. Delete stale WAL sidecars for every target DB (this tool removes them too):
       rm -f <data-dir>/<db>-wal <data-dir>/<db>-shm
  3. Run the restore with --confirm-live (and --replace if target DBs already exist).
  4. After the restore: python3 scripts/prepare_corpus.py --check
  5. Start in order: web, then MCP, then daily ingest.
  6. Verify /api/health (db/vector/data_fresh), MCP search_evidence and the SITREP list
     before reopening traffic."""

ALLOWED_MANIFEST_STATUS = {"ok", "warn"}
RESTORABLE_STATUS = {"ok", "warn"}
GROUP_ORDER = ("stores", "directories", "files")


class RestoreError(RuntimeError):
    """Checksum, manifest, usage or safety refusal (main returns exit code 2)."""


@dataclass
class RestoreEntry:
    """One selected manifest entry plus its verified/restored state."""

    group: str
    key: str
    entry: dict[str, Any]
    status: str
    kind: str
    artifact: str
    expected_sha256: str | None = None
    expected_bytes: int | None = None
    expected_files: int | None = None
    source: Path | None = None
    fallback: str = ""
    verify: str = "file"
    compressed: bool = False
    target_name: str = ""
    target_path: Path | None = None
    actual_sha256: str | None = None
    warnings: list[str] = field(default_factory=list)
    sqlite_records: list[dict[str, Any]] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.group}/{self.key}"


# ── generic helpers ─────────────────────────────────────────────────────────


def utcnow() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sha256_tree(root: Path) -> str:
    """Mirror of ``backup_run.sha256_tree``: sorted relative path + file sha256."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        digest.update(rel.encode())
        digest.update(b"\x00")
        digest.update(sha256_file(path).encode())
        digest.update(b"\n")
    return digest.hexdigest()


def directory_stats(root: Path) -> dict[str, int]:
    files = 0
    total = 0
    for path in root.rglob("*"):
        if path.is_file():
            files += 1
            total += path.stat().st_size
    return {"files": files, "bytes": total}


def _is_sidecar_name(name: str) -> bool:
    """True for ``<something>-wal`` / ``<something>-shm`` companion files."""
    if not name.endswith(WAL_SUFFIXES):
        return False
    return len(name) > max(len(suffix) for suffix in WAL_SUFFIXES)


def _looks_like_sqlite(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            return handle.read(len(SQLITE_MAGIC)) == SQLITE_MAGIC
    except OSError:
        return False


def _sqlite_uri(path: Path) -> str:
    # immutable=1 keeps validation read-only: SQLite must not create -wal/-shm sidecars
    # next to a backup artifact or a freshly restored DB (stale WAL replay is the hazard).
    return f"file:{quote(str(path))}?mode=ro&immutable=1"


def _remove_wal_sidecars(target: Path) -> list[str]:
    """Remove ``<target>-wal`` / ``<target>-shm`` (verified WAL-replay hazard)."""
    removed: list[str] = []
    for suffix in WAL_SUFFIXES:
        sidecar = Path(str(target) + suffix)
        if sidecar.is_symlink() or sidecar.exists():
            try:
                sidecar.unlink()
            except OSError as exc:
                raise RestoreError(f"cannot remove stale WAL sidecar {sidecar}: {exc}") from exc
            removed.append(sidecar.name)
    return removed


def _copy_stream(source: Path, destination: Path, mode: int = 0o600) -> None:
    """Copy bytes with fsync; never follows a symlink at the destination."""
    if _contains_symlink_path(destination):
        raise RestoreError(f"refusing to write through symlinked path: {destination}")
    if destination.is_symlink() or destination.exists():
        if destination.is_dir() and not destination.is_symlink():
            raise RestoreError(f"restore target is a directory where a file is expected: {destination}")
        destination.unlink()
    destination.parent.mkdir(parents=True, exist_ok=True)
    with source.open("rb") as reader, destination.open("wb") as writer:
        shutil.copyfileobj(reader, writer, length=1024 * 1024)
        writer.flush()
        os.fsync(writer.fileno())
    os.chmod(destination, mode)


def _gunzip_file(source: Path, destination: Path, mode: int = 0o600) -> None:
    if _contains_symlink_path(destination):
        raise RestoreError(f"refusing to write through symlinked path: {destination}")
    if destination.is_symlink() or destination.exists():
        if destination.is_dir() and not destination.is_symlink():
            raise RestoreError(f"restore target is a directory where a file is expected: {destination}")
        destination.unlink()
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with gzip.open(source, "rb") as reader, destination.open("wb") as writer:
            shutil.copyfileobj(reader, writer, length=1024 * 1024)
            writer.flush()
            os.fsync(writer.fileno())
    except (OSError, EOFError) as exc:
        with contextlib.suppress(OSError):
            destination.unlink()
        raise RestoreError(f"cannot decompress artifact {source.name}: {exc}") from exc
    os.chmod(destination, mode)


def _contains_symlink_path(path: Path) -> bool:
    """True when an existing ancestor/self component of ``path`` is a symlink."""
    current = path.parent
    while True:
        if current.is_symlink():
            return True
        if current.parent == current:
            return False
        current = current.parent


def _write_json_atomic(path: Path, payload: dict[str, Any], mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def _safe_component(value: str, *, label: str = "path") -> str:
    if not isinstance(value, str) or not value:
        raise RestoreError(f"unsafe {label}: empty value")
    if "\x00" in value or value in {".", ".."}:
        raise RestoreError(f"unsafe {label}: {value!r}")
    if value.startswith(("/", "\\")) or "/" in value or "\\" in value:
        raise RestoreError(f"unsafe {label}: {value!r} (must be a plain name)")
    return value


def _human_bytes(value: int | None) -> str:
    if value is None:
        return "?"
    if value < 1024:
        return f"{value} B"
    if value < 1024**2:
        return f"{value / 1024:.1f} KiB"
    if value < 1024**3:
        return f"{value / 1024**2:.1f} MiB"
    return f"{value / 1024**3:.2f} GiB"


# ── manifest loading / selection ────────────────────────────────────────────


def load_manifest(manifest_path: Path) -> dict[str, Any]:
    if not manifest_path.is_file():
        raise RestoreError(f"manifest not found: {manifest_path}")
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RestoreError(f"cannot read manifest {manifest_path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise RestoreError(f"manifest {manifest_path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise RestoreError(f"manifest {manifest_path} must be a JSON object")
    if data.get("schema") != SCHEMA_VERSION:
        raise RestoreError(
            f"unsupported manifest schema {data.get('schema')!r} in {manifest_path} (expected {SCHEMA_VERSION})"
        )
    manifest_status = data.get("status")
    if manifest_status not in ALLOWED_MANIFEST_STATUS | {"failed"}:
        raise RestoreError(f"manifest {manifest_path} has unknown status {manifest_status!r}")
    for group in GROUP_ORDER:
        value = data.get(group, {})
        if not isinstance(value, dict):
            raise RestoreError(f"manifest group {group!r} must be an object")
    if not any(data.get(group) for group in GROUP_ORDER):
        raise RestoreError(f"manifest {manifest_path} has no stores/directories/files entries")
    return data


def parse_stores_filter(raw: str | None) -> list[str] | None:
    if raw is None:
        return None
    names = [name.strip() for name in raw.split(",")]
    if any(not name for name in names):
        raise RestoreError("--stores contains an empty store name")
    deduped: list[str] = []
    for name in names:
        if name not in deduped:
            deduped.append(name)
    return deduped


def classify_kind(group: str, artifact: str) -> str:
    if group == "stores":
        return "db"
    if group == "directories":
        return "tar" if artifact.endswith(".tar.gz") else "dir"
    return "file"


def target_name_for(kind: str, artifact: str) -> str:
    if kind in {"db", "file"} and artifact.endswith(".gz"):
        return artifact[: -len(".gz")]
    if kind == "tar":
        return artifact[: -len(".tar.gz")]
    return artifact


def _entry_value(entry: dict[str, Any], name: str) -> Any:
    if name not in entry:
        return None
    value = entry.get(name)
    return value


def select_entries(
    manifest: dict[str, Any],
    stores_filter: list[str] | None,
    allow_partial: bool,
) -> tuple[list[RestoreEntry], list[dict[str, Any]], list[str], list[str]]:
    """Apply the status/partial policy and return restorable entries + skips/warnings."""
    restorable: list[RestoreEntry] = []
    skipped: list[dict[str, Any]] = []
    warnings: list[str] = []
    found: set[str] = set()
    manifest_status = manifest.get("status")

    if manifest_status == "failed" and not allow_partial:
        raise RestoreError(
            f"manifest status is 'failed' (run_id={manifest.get('run_id')!r}); refusing partial restore "
            "(pass --allow-partial to restore the entries that are ok)"
        )
    if manifest_status == "warn":
        warnings.append("manifest status is 'warn'; some optional artifacts may be missing")
    if manifest_status == "failed" and allow_partial:
        warnings.append("manifest status is 'failed'; restoring only entries with status ok/warn (--allow-partial)")

    for group in GROUP_ORDER:
        entries = manifest.get(group) or {}
        for key, entry in entries.items():
            if stores_filter is not None and key not in stores_filter:
                continue
            found.add(key)
            if not isinstance(entry, dict):
                raise RestoreError(f"manifest entry {group}/{key} is not an object")
            status = entry.get("status")
            status_text = status if isinstance(status, str) else "unknown"
            if status_text not in RESTORABLE_STATUS:
                # Optional entries can legitimately be not_applicable/skipped in an ok/warn
                # manifest (backup_run sets warn for optional sources); restore the rest.
                reason = entry.get("error") or status_text
                skipped.append({"group": group, "key": key, "status": status_text, "reason": str(reason)})
                if status_text not in {"not_applicable", "skipped"}:
                    warnings.append(f"{group}/{key} has status {status_text!r}; entry skipped")
                continue
            artifact = entry.get("artifact")
            try:
                artifact_name = _safe_component(artifact, label=f"artifact for {group}/{key}")
            except RestoreError as exc:
                raise RestoreError(f"{exc} (entry {group}/{key})") from exc
            kind = classify_kind(group, artifact_name)
            expected_sha = _entry_value(entry, "sha256")
            if expected_sha is not None and not isinstance(expected_sha, str):
                raise RestoreError(f"manifest entry {group}/{key} has a non-string sha256")
            expected_bytes = _entry_value(entry, "bytes")
            if expected_bytes is not None and not isinstance(expected_bytes, int):
                raise RestoreError(f"manifest entry {group}/{key} has a non-integer bytes value")
            expected_files = _entry_value(entry, "files")
            if expected_files is not None and not isinstance(expected_files, int):
                expected_files = None
            restorable.append(
                RestoreEntry(
                    group=group,
                    key=key,
                    entry=entry,
                    status=status_text,
                    kind=kind,
                    artifact=artifact_name,
                    expected_sha256=expected_sha,
                    expected_bytes=expected_bytes,
                    expected_files=expected_files,
                    target_name=target_name_for(kind, artifact_name),
                )
            )
    if stores_filter is not None:
        unknown = [name for name in stores_filter if name not in found]
        if unknown:
            available = sorted(key for group in GROUP_ORDER for key in (manifest.get(group) or {}))
            raise RestoreError(f"--stores contains unknown entries {unknown}; available: {available}")
    return restorable, skipped, warnings, sorted(found)


def _resolve_artifact(manifest_dir: Path, artifact: str) -> Path:
    candidate = manifest_dir / artifact
    if candidate.is_symlink():
        raise RestoreError(f"artifact {artifact!r} is a symlink; refusing ambiguous path")
    if candidate.resolve().parent != manifest_dir.resolve():
        raise RestoreError(f"artifact {artifact!r} resolves outside the manifest directory")
    return candidate


def resolve_sources(entries: list[RestoreEntry], manifest_path: Path) -> None:
    """Resolve each entry's on-disk artifact; accept age-converted .gz fallbacks."""
    manifest_dir = manifest_path.resolve().parent
    for item in entries:
        candidate = _resolve_artifact(manifest_dir, item.artifact)
        kind = item.kind
        if candidate.exists() and not candidate.is_symlink():
            if kind == "dir":
                if not candidate.is_dir():
                    raise RestoreError(
                        f"artifact {item.artifact!r} for {item.label} is not a directory as the manifest implies"
                    )
                if _tree_has_symlinks(candidate):
                    raise RestoreError(f"artifact directory {item.artifact!r} for {item.label} contains symlinks")
                item.source = candidate
                item.verify = "tree"
            else:
                if not candidate.is_file():
                    raise RestoreError(f"artifact {item.artifact!r} for {item.label} is not a regular file")
                item.source = candidate
                if item.artifact.endswith(".gz"):
                    # The manifest hashes the compressed artifact itself; restore decompresses it.
                    item.verify = "compressed-file"
                    item.compressed = True
                else:
                    item.verify = "file"
            continue
        # Age conversion in the backup job renames artifacts in place after a day. A
        # manifest that predates the compression is still usable: verify the payload
        # against the manifest hash.
        if kind in {"db", "file"} and not item.artifact.endswith(".gz"):
            fallback = Path(str(candidate) + ".gz")
            if fallback.is_file() and not fallback.is_symlink():
                item.source = fallback
                item.fallback = "gz"
                item.verify = "decompressed-content"
                item.compressed = True
                item.warnings.append(
                    f"artifact age-converted in place; verifying gzip fallback {fallback.name} against the manifest hash"
                )
                continue
        if kind == "dir":
            fallback = Path(str(candidate) + ".tar.gz")
            if fallback.is_file() and not fallback.is_symlink():
                item.source = fallback
                item.fallback = "tar"
                item.verify = "deferred-tree"
                item.compressed = True
                item.warnings.append(
                    f"directory age-converted in place; verifying tree hash after extracting {fallback.name}"
                )
                _validated_tar_members(fallback)
                continue
        alternatives: list[str] = []
        if kind in {"db", "file"} and not item.artifact.endswith(".gz"):
            alternatives.append(Path(str(candidate) + ".gz").name)
        if kind == "dir":
            alternatives.append(Path(str(candidate) + ".tar.gz").name)
        expected = " or ".join(repr(name) for name in [item.artifact, *alternatives])
        raise RestoreError(f"artifact missing for {item.label}: expected {expected} in {manifest_dir}")


def _tree_has_symlinks(root: Path) -> bool:
    for path in root.rglob("*"):
        if path.is_symlink():
            return True
    return False


# ── verification (before any write) ─────────────────────────────────────────


def verify_entries(entries: list[RestoreEntry]) -> None:
    """Verify all manifest sha256/bytes BEFORE any target is written (exit 2 on mismatch)."""
    for item in entries:
        if item.verify == "file":
            if item.expected_sha256 is None:
                raise RestoreError(f"manifest has no sha256 for {item.label} artifact {item.artifact!r}")
            actual = sha256_file(item.source)  # type: ignore[arg-type]
            _check_sha(item, actual)
            _check_size(item, item.source.stat().st_size)  # type: ignore[union-attr]
        elif item.verify == "compressed-file":
            if item.expected_sha256 is None:
                raise RestoreError(f"manifest has no sha256 for {item.label} artifact {item.artifact!r}")
            actual = sha256_file(item.source)  # type: ignore[arg-type]
            _check_sha(item, actual)
            _check_size(item, item.source.stat().st_size)  # type: ignore[union-attr]
            if item.kind == "tar":
                _validated_tar_members(item.source)  # type: ignore[arg-type]
        elif item.verify == "decompressed-content":
            if item.expected_sha256 is None:
                raise RestoreError(f"manifest has no sha256 for {item.label} artifact {item.artifact!r}")
            actual, size = _hash_gzip_content(item.source)  # type: ignore[arg-type]
            _check_sha(item, actual)
            _check_size(item, size)
        elif item.verify == "tree":
            if item.expected_sha256 is not None:
                actual = sha256_tree(item.source)  # type: ignore[arg-type]
                _check_sha(item, actual)
            else:
                item.warnings.append(f"manifest has no sha256 for directory {item.label}; tree hash not verified")
            stats = directory_stats(item.source)  # type: ignore[arg-type]
            _check_size(item, stats["bytes"])
            if item.expected_files is not None and stats["files"] != item.expected_files:
                raise RestoreError(
                    f"file-count mismatch for {item.label} artifact {item.artifact!r}: "
                    f"expected {item.expected_files}, got {stats['files']}"
                )
        elif item.verify == "deferred-tree":
            # The manifest hashes the directory tree (``backup_run.sha256_tree``), not the
            # .tar.gz file. Hash the restored-equivalent archive content in place so
            # --verify-only enforces the same tree hash/bytes/files as the isolated restore
            # (and a tampered directory sha256 is refused before any write).
            actual, stats = _tar_tree_hash(item.source)  # type: ignore[arg-type]
            if item.expected_sha256 is not None:
                _check_sha(item, actual)
            else:
                item.actual_sha256 = actual
                item.warnings.append(f"manifest has no sha256 for directory {item.label}; tree hash not verified")
            _check_size(item, stats["bytes"])
            if item.expected_files is not None and stats["files"] != item.expected_files:
                raise RestoreError(
                    f"file-count mismatch for {item.label} artifact {item.artifact!r}: "
                    f"expected {item.expected_files}, got {stats['files']}"
                )
        else:  # pragma: no cover - defensive
            raise RestoreError(f"internal error: unknown verification mode {item.verify!r}")


def _check_sha(item: RestoreEntry, actual: str) -> None:
    item.actual_sha256 = actual
    if item.expected_sha256 is not None and actual != item.expected_sha256:
        raise RestoreError(
            f"checksum mismatch for {item.label} artifact {item.artifact!r}: "
            f"expected {item.expected_sha256}, got {actual} (nothing was written)"
        )
    if item.expected_sha256 is None:
        item.warnings.append(f"manifest has no sha256 for {item.label} artifact {item.artifact!r}")


def _check_size(item: RestoreEntry, actual: int) -> None:
    if item.expected_bytes is not None and actual != item.expected_bytes:
        raise RestoreError(
            f"size mismatch for {item.label} artifact {item.artifact!r}: "
            f"expected {item.expected_bytes} bytes, got {actual} (nothing was written)"
        )


def _hash_gzip_content(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    try:
        with gzip.open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
                size += len(block)
    except (OSError, EOFError) as exc:
        raise RestoreError(f"cannot decompress artifact {path.name}: {exc}") from exc
    return digest.hexdigest(), size


# ── tar safety ──────────────────────────────────────────────────────────────


def _validated_tar_members(archive_path: Path) -> list[tarfile.TarInfo]:
    """Validate every member name/link type so extraction cannot escape the target."""
    members: list[tarfile.TarInfo] = []
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for member in archive.getmembers():
                name = member.name
                if not isinstance(name, str) or not name:
                    raise RestoreError(f"unsafe tar member name {name!r} in {archive_path.name}")
                if "\x00" in name:
                    raise RestoreError(f"unsafe tar member name {name!r} in {archive_path.name}")
                pure = PurePosixPath(name)
                if pure.is_absolute() or ".." in pure.parts:
                    raise RestoreError(f"unsafe tar member {name!r} in {archive_path.name} (path traversal)")
                if member.issym() or member.islnk():
                    raise RestoreError(f"unsafe tar member {name!r} in {archive_path.name} (links are not restored)")
                if not (member.isfile() or member.isdir()):
                    raise RestoreError(f"unsafe tar member {name!r} in {archive_path.name} (unsupported member type)")
                members.append(member)
    except (tarfile.TarError, OSError) as exc:
        raise RestoreError(f"cannot read tar archive {archive_path.name}: {exc}") from exc
    return members


def _normalized_tar_member_path(member: tarfile.TarInfo) -> str:
    """Normalize a tar member path to the relative POSIX path extraction produces."""
    normalized = PurePosixPath(member.name).as_posix()
    parts = PurePosixPath(normalized).parts
    if not normalized or normalized == "." or not parts:
        raise RestoreError(f"unsafe tar member name {member.name!r}: empty path")
    if PurePosixPath(normalized).is_absolute() or ".." in parts:
        raise RestoreError(f"unsafe tar member name {member.name!r}: path traversal")
    return normalized


def _tar_tree_hash(archive_path: Path) -> tuple[str, dict[str, int]]:
    """Hash an archive's restored-equivalent file tree without extracting it.

    Mirrors ``backup_run.sha256_tree`` on the extracted directory: sorted normalized
    relative paths, then ``relpath + b"\x00" + sha256(file content) + b"\n"`` for every
    regular file. Returns ``(tree_sha256, {"files": n, "bytes": total})`` so the caller
    can enforce the manifest's directory ``sha256``/``bytes``/``files`` metadata.
    """
    members = [member for member in _validated_tar_members(archive_path) if member.isfile()]
    entries: list[tuple[str, tarfile.TarInfo]] = []
    seen: set[str] = set()
    for member in members:
        relative = _normalized_tar_member_path(member)
        if relative in seen:
            raise RestoreError(f"unsafe tar member {member.name!r} in {archive_path.name}: duplicate path")
        seen.add(relative)
        entries.append((relative, member))
    # pathlib orders paths component-by-component (not as plain strings), matching
    # ``backup_run.sha256_tree``'s ``sorted(root.rglob("*"))``.
    entries.sort(key=lambda entry: PurePosixPath(entry[0]).parts)
    digest = hashlib.sha256()
    total = 0
    try:
        with tarfile.open(archive_path, "r:gz") as archive:
            for relative, member in entries:
                stream = archive.extractfile(member)
                if stream is None:
                    raise RestoreError(f"cannot read tar member {member.name!r} in {archive_path.name}")
                file_digest = hashlib.sha256()
                with stream:
                    while True:
                        block = stream.read(1024 * 1024)
                        if not block:
                            break
                        file_digest.update(block)
                        total += len(block)
                digest.update(relative.encode())
                digest.update(b"\x00")
                digest.update(file_digest.hexdigest().encode())
                digest.update(b"\n")
    except (tarfile.TarError, OSError) as exc:
        raise RestoreError(f"cannot read tar archive {archive_path.name}: {exc}") from exc
    return digest.hexdigest(), {"files": len(entries), "bytes": total}


def _extract_tar(archive_path: Path, target: Path, *, include_sidecars: bool) -> list[str]:
    """Safely extract a validated tar.gz into ``target``; returns skipped sidecar names."""
    members = _validated_tar_members(archive_path)
    selected: list[tarfile.TarInfo] = []
    skipped: list[str] = []
    for member in members:
        if not include_sidecars and _is_sidecar_name(PurePosixPath(member.name).name):
            skipped.append(member.name)
            continue
        selected.append(member)
    target.mkdir(parents=True, exist_ok=False)
    os.chmod(target, 0o700)
    with tarfile.open(archive_path, "r:gz") as archive:
        archive.extractall(target, members=selected, filter="data")
    _secure_tree(target)
    return skipped


def _secure_tree(root: Path) -> None:
    """Restricted permissions: directories 700, regular files 600."""
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise RestoreError(f"restored tree contains an unexpected symlink: {path}")
        if path.is_dir():
            os.chmod(path, 0o700)
        elif path.is_file():
            os.chmod(path, 0o600)
    os.chmod(root, 0o700)


def _sweep_wal_sidecars(roots: list[Path]) -> list[str]:
    removed: list[str] = []
    for root in roots:
        for path in sorted(root.rglob("*-wal")) + sorted(root.rglob("*-shm")):
            if path.is_symlink() or not path.is_file():
                continue
            base = path.with_name(path.name.rsplit("-", 1)[0])
            if _looks_like_sqlite(base) or base.suffix in {".db", ".sqlite3"}:
                with contextlib.suppress(OSError):
                    path.unlink()
                    removed.append(str(path))
    return removed


# ── restore writers ─────────────────────────────────────────────────────────


def _prepare_file_target(target: Path) -> None:
    if target.is_symlink() or target.exists():
        if target.is_dir() and not target.is_symlink():
            shutil.rmtree(target)
        else:
            target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)


def _write_file_entry(item: RestoreEntry, target: Path) -> list[str]:
    wal_removed = _remove_wal_sidecars(target)
    _prepare_file_target(target)
    if item.compressed:
        _gunzip_file(item.source, target)  # type: ignore[arg-type]
    else:
        _copy_stream(item.source, target)  # type: ignore[arg-type]
    wal_removed.extend(_remove_wal_sidecars(target))
    return wal_removed


def _copy_directory(source: Path, target: Path) -> list[str]:
    """Copy a raw directory artifact with restricted modes, skipping WAL sidecars."""
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()
    target.mkdir(parents=True, exist_ok=False)
    os.chmod(target, 0o700)
    skipped: list[str] = []
    for current, directories, files in os.walk(source):
        current_path = Path(current)
        relative = current_path.relative_to(source)
        destination = target / relative if str(relative) != "." else target
        destination.mkdir(parents=True, exist_ok=True)
        os.chmod(destination, 0o700)
        for name in list(directories):
            source_child = current_path / name
            if source_child.is_symlink():
                raise RestoreError(f"artifact directory contains a symlink: {source_child}")
            (destination / name).mkdir(exist_ok=True)
            os.chmod(destination / name, 0o700)
        for name in files:
            source_child = current_path / name
            if source_child.is_symlink():
                raise RestoreError(f"artifact directory contains a symlink: {source_child}")
            if _is_sidecar_name(name):
                skipped.append(str(source_child))
                continue
            _copy_stream(source_child, destination / name)
    return skipped


def restore_entries(entries: list[RestoreEntry], output_dir: Path) -> list[str]:
    """Write all verified entries into the isolated output directory."""
    wal_removed: list[str] = []
    for item in entries:
        target = output_dir / item.target_name
        item.target_path = target
        if item.kind in {"db", "file"}:
            wal_removed.extend(_write_file_entry(item, target))
        elif item.kind == "dir" and item.fallback == "tar":
            staging = output_dir / f".restore-staging-{os.getpid()}-{item.key}"
            try:
                skipped = _extract_tar(item.source, staging, include_sidecars=True)  # type: ignore[arg-type]
                expected = item.expected_sha256
                if expected is not None:
                    actual = sha256_tree(staging)
                    item.actual_sha256 = actual
                    if actual != expected:
                        raise RestoreError(
                            f"tree-hash mismatch for {item.label} artifact {item.artifact!r} "
                            f"(from {item.source.name}): expected {expected}, got {actual}"
                        )
                stats = directory_stats(staging)
                _check_size(item, stats["bytes"])
                if item.expected_files is not None and stats["files"] != item.expected_files:
                    raise RestoreError(
                        f"file-count mismatch for {item.label} artifact {item.artifact!r}: "
                        f"expected {item.expected_files}, got {stats['files']}"
                    )
                sidecars = _sweep_wal_sidecars([staging])
                item.warnings.extend(Path(name).name for name in sidecars)
                if target.is_symlink() or target.exists():
                    _prepare_directory_target(target)
                os.replace(staging, target)
                _secure_tree(target)
                item.warnings.extend(f"skipped WAL sidecar member {name}" for name in skipped)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
        elif item.kind == "dir":
            sidecars = _copy_directory(item.source, target)  # type: ignore[arg-type]
            item.warnings.extend(f"skipped WAL sidecar {Path(name).name}" for name in sidecars)
            wal_removed.extend(_sweep_wal_sidecars([target]))
        elif item.kind == "tar":
            if target.is_symlink() or target.exists():
                _prepare_directory_target(target)
            skipped = _extract_tar(item.source, target, include_sidecars=False)  # type: ignore[arg-type]
            item.warnings.extend(f"skipped WAL sidecar member {name}" for name in skipped)
            wal_removed.extend(_sweep_wal_sidecars([target]))
        else:  # pragma: no cover - defensive
            raise RestoreError(f"internal error: cannot restore kind {item.kind!r}")
    return wal_removed


def _prepare_directory_target(target: Path) -> None:
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        if target.is_dir():
            shutil.rmtree(target)
        else:
            target.unlink()


# ── post-restore validation ─────────────────────────────────────────────────


def _read_sqlite(path: Path) -> tuple[str | None, dict[str, int], str]:
    """Return (integrity text or None on error, known-table row counts, error text)."""
    try:
        conn = sqlite3.connect(_sqlite_uri(path), uri=True, timeout=30)
    except sqlite3.Error as exc:
        return None, {}, f"{type(exc).__name__}: {exc}"
    try:
        rows: dict[str, int] = {}
        existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in KNOWN_TABLES:
            if table not in existing:
                continue
            try:
                rows[table] = int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            except sqlite3.Error:
                continue
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        return str(integrity), rows, ""
    except sqlite3.Error as exc:
        return None, {}, f"{type(exc).__name__}: {exc}"
    finally:
        conn.close()


def _sqlite_candidates(item: RestoreEntry) -> list[Path]:
    if item.target_path is None:
        return []
    if item.kind == "db":
        return [item.target_path]
    if item.kind == "file":
        return [item.target_path] if _looks_like_sqlite(item.target_path) else []
    candidates: list[Path] = []
    if item.target_path.is_dir():
        for path in sorted(item.target_path.rglob("*")):
            if path.is_file() and _looks_like_sqlite(path):
                candidates.append(path)
    return candidates


def validate_entries(entries: list[RestoreEntry]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run ``PRAGMA integrity_check`` on every restored SQLite file; collect row counts."""
    records: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for item in entries:
        item.sqlite_records = []
        for path in _sqlite_candidates(item):
            integrity, rows, error = _read_sqlite(path)
            record: dict[str, Any] = {
                "entry": item.label,
                "artifact": item.artifact,
                "file": str(path),
                "integrity": integrity if integrity is not None else "error",
                "rows": rows,
            }
            if error:
                record["error"] = error
            item.sqlite_records.append(record)
            records.append(record)
            if integrity != "ok":
                failures.append(
                    {
                        "entry": item.label,
                        "artifact": item.artifact,
                        "file": str(path),
                        "error": error or f"integrity_check returned {integrity!r}",
                    }
                )
            _remove_wal_sidecars(path)
        if item.kind == "db" and not item.sqlite_records:
            failures.append(
                {
                    "entry": item.label,
                    "artifact": item.artifact,
                    "file": str(item.target_path),
                    "error": "restored artifact is not a readable SQLite database",
                }
            )
    return records, failures


# ── report / output ─────────────────────────────────────────────────────────


def entry_report(item: RestoreEntry) -> dict[str, Any]:
    integrity = "not-applicable"
    if item.sqlite_records:
        integrity = "ok" if all(record["integrity"] == "ok" for record in item.sqlite_records) else "failed"
    record: dict[str, Any] = {
        "group": item.group,
        "key": item.key,
        "artifact": item.artifact,
        "kind": item.kind,
        "status": "failed" if integrity == "failed" else "ok",
        "sha256_expected": item.expected_sha256,
        "sha256_actual": item.actual_sha256,
        "bytes_expected": item.expected_bytes,
        "integrity": integrity,
        "rows": {key: value for record in item.sqlite_records for key, value in record["rows"].items()},
        "sqlite": item.sqlite_records,
        "target": item.target_name,
        "target_path": str(item.target_path) if item.target_path else None,
        "compressed_fallback": bool(item.fallback),
        "warnings": item.warnings,
    }
    return record


def build_report(
    *,
    mode: str,
    manifest_path: Path,
    manifest: dict[str, Any],
    output_dir: Path | None,
    live_dir: Path | None,
    entries: list[RestoreEntry],
    skipped: list[dict[str, Any]],
    warnings: list[str],
    failures: list[dict[str, Any]],
    sqlite_records: list[dict[str, Any]],
    wal_removed: list[str],
    pre_restore_backups: list[str],
    args: argparse.Namespace,
    started: datetime,
) -> dict[str, Any]:
    status = "ok" if not failures else "failed"
    return {
        "schema": SCHEMA_VERSION,
        "tool": TOOL_NAME,
        "mode": mode,
        "status": status,
        "started_at": iso(started),
        "finished_at": iso(utcnow()),
        "duration_seconds": round((utcnow() - started).total_seconds(), 2),
        "manifest": {
            "path": str(manifest_path.resolve()),
            "run_id": manifest.get("run_id"),
            "status": manifest.get("status"),
            "backup_dir": manifest.get("backup_dir"),
        },
        "output_dir": str(output_dir) if output_dir else None,
        "live_dir": str(live_dir) if live_dir else None,
        "options": {
            "stores": parse_stores_filter(args.stores),
            "allow_partial": bool(args.allow_partial),
            "confirm": bool(args.confirm),
            "confirm_live": bool(args.confirm_live),
            "replace": bool(args.replace),
            "verify_only": bool(args.verify_only),
        },
        "entries": [entry_report(item) for item in entries],
        "skipped": skipped,
        "warnings": warnings,
        "errors": failures,
        "validation": {
            "sqlite_files": len(sqlite_records),
            "integrity_failures": [failure for failure in failures if failure.get("file")],
        },
        "wal_removed": sorted(set(wal_removed)),
        "pre_restore_backups": pre_restore_backups,
    }


def emit_summary(report: dict[str, Any], *, report_path: Path | None = None) -> None:
    manifest = report["manifest"]
    lines = [
        f"Restore {report['status']}: mode={report['mode']} manifest_run={manifest.get('run_id')} "
        f"manifest_status={manifest.get('status')}",
    ]
    if report.get("output_dir"):
        lines.append(f"  output: {report['output_dir']}")
    if report.get("live_dir"):
        lines.append(f"  live: {report['live_dir']}")
    lines.append(f"  entries: {len(report['entries'])} restored, {len(report['skipped'])} skipped")
    for record in report["entries"]:
        parts = [f"  {record['group']}/{record['key']}: {record['artifact']}"]
        if record["compressed_fallback"]:
            parts.append("(compressed fallback)")
        parts.append(f"integrity={record['integrity']}")
        if record["rows"]:
            parts.append("rows=" + json.dumps(record["rows"], sort_keys=True))
        lines.append(" ".join(parts))
    for record in report["skipped"]:
        lines.append(f"  skipped {record['group']}/{record['key']}: {record['reason']}")
    for warning in report["warnings"]:
        lines.append(f"  warning: {warning}")
    for failure in report["errors"]:
        lines.append(f"  FAILED {failure.get('entry', '?')}: {failure.get('error', 'validation failed')}")
    if report.get("pre_restore_backups"):
        lines.append(f"  pre-restore backups: {len(report['pre_restore_backups'])}")
    if report_path is not None:
        lines.append(f"  report: {report_path}")
    print("\n".join(lines), flush=True)


# ── isolated / verify-only modes ────────────────────────────────────────────


def prepare_output_dir(output_dir: Path, manifest_path: Path, confirm: bool) -> Path:
    if output_dir.is_symlink():
        raise RestoreError(f"output dir is a symlink; refusing ambiguous path: {output_dir}")
    output = output_dir.resolve()
    manifest_dir = manifest_path.resolve().parent
    if output == Path("/"):
        raise RestoreError("refusing to restore into the filesystem root")
    if output == manifest_dir or manifest_dir.is_relative_to(output):
        raise RestoreError(
            f"output dir {output} contains the manifest/backup artifacts; choose a dedicated restore dir"
        )
    if output.exists() and not output.is_dir():
        raise RestoreError(f"output dir exists and is not a directory: {output}")
    if output.exists() and any(output.iterdir()) and not confirm:
        raise RestoreError(
            f"output dir {output} is not empty; pass --confirm to restore into it (existing files may be replaced)"
        )
    output.mkdir(parents=True, exist_ok=True)
    os.chmod(output, 0o700)
    return output


def _ensure_target_not_source(item: RestoreEntry, target: Path) -> None:
    if item.source is None:
        raise RestoreError(f"internal error: {item.label} has no resolved source")
    if target.resolve() == item.source.resolve():
        raise RestoreError(f"unsafe target for {item.label}: would overwrite its own backup artifact {target}")


def run_isolated(args: argparse.Namespace) -> int:
    started = utcnow()
    manifest_path: Path = args.manifest
    manifest = load_manifest(manifest_path)
    stores_filter = parse_stores_filter(args.stores)
    entries, skipped, warnings, _found = select_entries(manifest, stores_filter, args.allow_partial)
    if not entries:
        raise RestoreError("no restorable entries selected")
    resolve_sources(entries, manifest_path)
    verify_entries(entries)
    for item in entries:
        _ensure_target_not_source(item, args.output_dir / item.target_name)
    output_dir = prepare_output_dir(args.output_dir, manifest_path, args.confirm)
    wal_removed = restore_entries(entries, output_dir)
    sqlite_records, failures = validate_entries(entries)
    report = build_report(
        mode="isolated",
        manifest_path=manifest_path,
        manifest=manifest,
        output_dir=output_dir,
        live_dir=None,
        entries=entries,
        skipped=skipped,
        warnings=warnings,
        failures=failures,
        sqlite_records=sqlite_records,
        wal_removed=wal_removed,
        pre_restore_backups=[],
        args=args,
        started=started,
    )
    report_path = output_dir / "restore_report.json"
    _write_json_atomic(report_path, report)
    emit_summary(report, report_path=report_path)
    return 0 if report["status"] == "ok" else 1


def run_verify_only(args: argparse.Namespace) -> int:
    started = utcnow()
    manifest_path: Path = args.manifest
    manifest = load_manifest(manifest_path)
    stores_filter = parse_stores_filter(args.stores)
    entries, skipped, warnings, _found = select_entries(manifest, stores_filter, args.allow_partial)
    if not entries:
        raise RestoreError("no verifiable entries selected")
    resolve_sources(entries, manifest_path)
    verify_entries(entries)

    sqlite_records: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for item in entries:
        if item.source is None:
            continue
        candidates: list[Path] = []
        if item.kind == "db":
            with _materialized_sqlite(item) as candidate:
                candidates = [candidate]
        elif item.kind == "dir" and item.source.is_dir():
            candidates = [
                path for path in sorted(item.source.rglob("*")) if path.is_file() and _looks_like_sqlite(path)
            ]
        elif item.kind == "file" and _looks_like_sqlite(item.source):
            candidates = [item.source]
        for candidate in candidates:
            integrity, rows, error = _read_sqlite(candidate)
            record: dict[str, Any] = {
                "entry": item.label,
                "artifact": item.artifact,
                "file": str(candidate),
                "integrity": integrity if integrity is not None else "error",
                "rows": rows,
            }
            if error:
                record["error"] = error
            item.sqlite_records.append(record)
            sqlite_records.append(record)
            if integrity != "ok":
                failures.append(
                    {
                        "entry": item.label,
                        "artifact": item.artifact,
                        "file": str(candidate),
                        "error": error or f"integrity_check returned {integrity!r}",
                    }
                )
    report = build_report(
        mode="verify-only",
        manifest_path=manifest_path,
        manifest=manifest,
        output_dir=args.output_dir,
        live_dir=None,
        entries=entries,
        skipped=skipped,
        warnings=warnings,
        failures=failures,
        sqlite_records=sqlite_records,
        wal_removed=[],
        pre_restore_backups=[],
        args=args,
        started=started,
    )
    report_path: Path | None = None
    if args.output_dir is not None:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        report_path = args.output_dir / "restore_report.json"
        _write_json_atomic(report_path, report)
    emit_summary(report, report_path=report_path)
    return 0 if report["status"] == "ok" else 1


@contextlib.contextmanager
def _materialized_sqlite(item: RestoreEntry):
    """Yield a readable SQLite path for a (possibly gzip-compressed) DB artifact."""
    if not item.compressed:
        yield item.source
        return
    with tempfile.TemporaryDirectory(prefix="restore-verify-") as temporary:
        target = Path(temporary) / "artifact.db"
        _gunzip_file(item.source, target)  # type: ignore[arg-type]
        yield target


# ── live restore ────────────────────────────────────────────────────────────


def _live_target_name(item: RestoreEntry) -> str:
    """Map ``<family>_<timestamp>.db[.gz]`` to the canonical live ``<family>.db``."""
    name = item.artifact
    for suffix in (".gz", ".db"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    name = _safe_component(name, label=f"live target name for {item.label}")
    match = re.fullmatch(r"(?P<family>.+)_\d{8}_\d{4}", name)
    family = match.group("family") if match else (name or item.key)
    family = _safe_component(family, label=f"live target family for {item.label}")
    return f"{family}.db"


def _find_in_use(paths: list[Path]) -> dict[str, list[str]]:
    """Best-effort open-handle check via /proc or lsof, plus Linux locks."""
    targets: dict[Path, list[str]] = {}
    for path in paths:
        try:
            if path.exists():
                targets[path.resolve()] = []
        except OSError:
            continue
    if not targets:
        return {}
    proc = Path("/proc")
    if proc.is_dir():
        for process in proc.iterdir():
            if not process.name.isdigit():
                continue
            try:
                descriptors = list((process / "fd").iterdir())
            except OSError:
                continue
            for descriptor in descriptors:
                try:
                    link = os.readlink(descriptor)
                except OSError:
                    continue
                if link.endswith(" (deleted)"):
                    link = link[: -len(" (deleted)")]
                try:
                    real = Path(os.path.realpath(link))
                except OSError:
                    continue
                if real in targets:
                    holder = f"pid {process.name}"
                    with contextlib.suppress(OSError):
                        holder += f" ({Path(process / 'comm').read_text(encoding='utf-8').strip()})"
                    targets[real].append(holder)
        locked = _locked_inodes()
        for path in targets:
            try:
                inode = path.stat().st_ino
            except OSError:
                continue
            if inode in locked:
                targets[path].append(f"kernel lock ({locked[inode]})")
    else:
        # macOS and BSD do not expose /proc/<pid>/fd. Use lsof there so the
        # live-restore guard still refuses to replace a DB held by another
        # process (including a process that has only opened/read the database).
        lsof = shutil.which("lsof")
        if lsof:
            for path in targets:
                try:
                    result = subprocess.run(
                        [lsof, "-t", str(path)],
                        check=False,
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    continue
                targets[path].extend(f"pid {pid.strip()} (lsof)" for pid in result.stdout.splitlines() if pid.strip())
    return {str(path): sorted(set(holders)) for path, holders in targets.items() if holders}


def _locked_inodes() -> dict[int, str]:
    try:
        text = Path("/proc/locks").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    locked: dict[int, str] = {}
    for line in text.splitlines():
        fields = line.split()
        for candidate in fields[4:]:
            if candidate.count(":") != 2:
                continue
            try:
                inode = int(candidate.rsplit(":", 1)[1])
            except ValueError:
                continue
            owner = fields[4] if len(fields) > 4 else "?"
            locked[inode] = f"pid {owner}"
    return locked


def _backup_live_target(target: Path, timestamp: str) -> Path:
    backup = target.with_name(f"{target.name}.{timestamp}.pre-restore.bak")
    counter = 1
    while backup.exists():
        backup = target.with_name(f"{target.name}.{timestamp}.{counter}.pre-restore.bak")
        counter += 1
    _copy_stream(target, backup)
    for suffix in WAL_SUFFIXES:
        sidecar = Path(str(target) + suffix)
        if sidecar.is_file() and not sidecar.is_symlink():
            _copy_stream(sidecar, Path(str(backup) + suffix))
    return backup


def run_live(args: argparse.Namespace) -> int:
    if not args.confirm_live:
        print("Refusing live restore without --confirm-live (guarded mode).", file=sys.stderr)
        print(LIVE_STEPS, file=sys.stderr)
        return 2
    started = utcnow()
    manifest_path: Path = args.manifest
    manifest = load_manifest(manifest_path)
    stores_filter = parse_stores_filter(args.stores)
    entries, skipped, warnings, _found = select_entries(manifest, stores_filter, args.allow_partial)
    live_dir = args.into_live.resolve()
    if not live_dir.is_dir():
        raise RestoreError(f"--into-live target must be an existing directory: {live_dir}")
    if live_dir == manifest_path.resolve().parent:
        raise RestoreError("--into-live must not be the backup directory (choose the live data volume dir)")

    db_entries = [item for item in entries if item.kind == "db"]
    for item in entries:
        if item.kind != "db":
            skipped.append(
                {
                    "group": item.group,
                    "key": item.key,
                    "status": item.status,
                    "reason": "live mode restores SQLite stores only; restore directories/files into an isolated target",
                }
            )
            warnings.append(f"{item.label} is not a SQLite store; skipped by live restore")
    if not db_entries:
        raise RestoreError("no restorable SQLite store entries selected for live restore")

    resolve_sources(db_entries, manifest_path)
    verify_entries(db_entries)

    plan: list[RestoreEntry] = []
    planned_targets: set[Path] = set()
    for item in db_entries:
        target = live_dir / _live_target_name(item)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise RestoreError(f"live target is not a regular file: {target}")
        if target in planned_targets:
            raise RestoreError(f"duplicate live target for {item.label}: {target}")
        if target.exists() and not args.replace:
            raise RestoreError(
                f"live target exists: {target}; refusing to replace it without --replace "
                "(a timestamped .pre-restore.bak is written when replacing)"
            )
        _ensure_target_not_source(item, target)
        item.target_path = target
        planned_targets.add(target)
        plan.append(item)

    live_paths: list[Path] = []
    for item in plan:
        if item.target_path is None:
            continue
        live_paths.extend(
            [item.target_path, Path(str(item.target_path) + "-wal"), Path(str(item.target_path) + "-shm")]
        )
    in_use = _find_in_use(live_paths)
    if in_use:
        details = "; ".join(f"{path}: {', '.join(holders)}" for path, holders in in_use.items())
        print(LIVE_STEPS, file=sys.stderr)
        raise RestoreError(f"live target database files are in use ({details}); stop the containers first")
    print(LIVE_STEPS, flush=True)
    for item in plan:
        wal = Path(str(item.target_path) + "-wal")
        if wal.is_file() and wal.stat().st_size > 0:
            warnings.append(f"stale WAL present for {item.target_path.name}; it will be removed before the restore")
    timestamp = utcnow().strftime("%Y%m%d_%H%M%S")
    staged: list[Path] = []
    failures: list[dict[str, Any]] = []
    try:
        for item in plan:
            staging = live_dir / f".restore-{timestamp}-{_safe_component(item.key)}.tmp"
            staged.append(staging)
            item.target_path = staging
            _write_file_entry(item, staging)  # staging only; live sidecars are cleaned at commit
            integrity, rows, error = _read_sqlite(staging)
            record = {
                "entry": item.label,
                "artifact": item.artifact,
                "file": str(item.target_path),
                "integrity": integrity if integrity is not None else "error",
                "rows": rows,
            }
            if error:
                record["error"] = error
            item.sqlite_records = [record]
            if integrity != "ok":
                failures.append(
                    {
                        "entry": item.label,
                        "artifact": item.artifact,
                        "file": str(staging),
                        "error": error or f"integrity_check returned {integrity!r}",
                    }
                )
            _remove_wal_sidecars(staging)
        if failures:
            emit_summary(
                build_report(
                    mode="live",
                    manifest_path=manifest_path,
                    manifest=manifest,
                    output_dir=None,
                    live_dir=live_dir,
                    entries=plan,
                    skipped=skipped,
                    warnings=warnings,
                    failures=failures,
                    sqlite_records=[record for item in plan for record in item.sqlite_records],
                    wal_removed=[],
                    pre_restore_backups=[],
                    args=args,
                    started=started,
                )
            )
            print(
                "Live restore aborted: staged databases failed validation; live files were not changed.",
                file=sys.stderr,
            )
            return 1

        pre_restore_backups: list[str] = []
        for item in plan:
            target = live_dir / _live_target_name(item)
            # Snapshot the pre-restore state (including WAL sidecars) before deleting anything,
            # then remove the stale sidecars so they can never replay over the restored DB.
            if target.exists():
                backup = _backup_live_target(target, timestamp)
                pre_restore_backups.append(str(backup))
            _remove_wal_sidecars(target)
            os.replace(item.target_path, target)  # type: ignore[arg-type]
            os.chmod(target, 0o600)
            _remove_wal_sidecars(target)
            item.target_path = target
            item.sqlite_records = []
    finally:
        for staging in staged:
            with contextlib.suppress(OSError):
                staging.unlink()

    sqlite_records, validation_failures = validate_entries(plan)
    report = build_report(
        mode="live",
        manifest_path=manifest_path,
        manifest=manifest,
        output_dir=None,
        live_dir=live_dir,
        entries=plan,
        skipped=skipped,
        warnings=warnings,
        failures=validation_failures,
        sqlite_records=sqlite_records,
        wal_removed=[],
        pre_restore_backups=pre_restore_backups,
        args=args,
        started=started,
    )
    emit_summary(report)
    print("RESTORE_REPORT_JSON " + json.dumps(report, sort_keys=True), flush=True)
    print("Live restore committed; remember the required steps above (stop containers, remove -wal/-shm, then verify).")
    return 0 if report["status"] == "ok" else 1


# ── CLI ─────────────────────────────────────────────────────────────────────


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verified restore of a Sightline nightly backup manifest (isolated or guarded live).",
    )
    parser.add_argument("--manifest", type=Path, required=True, help="manifest_<run_id>.json or latest.json")
    parser.add_argument("--output-dir", type=Path, default=None, help="isolated restore target directory")
    parser.add_argument("--stores", default=None, help="comma-separated subset of entries to restore")
    parser.add_argument(
        "--allow-partial",
        action="store_true",
        help="restore the entries that are ok even if the manifest/status is failed",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="confirm writing into an existing non-empty --output-dir",
    )
    parser.add_argument("--verify-only", action="store_true", help="verify checksums/integrity without restoring")
    parser.add_argument("--into-live", type=Path, default=None, help="guarded live restore into one data directory")
    parser.add_argument("--confirm-live", action="store_true", help="required confirmation for --into-live")
    parser.add_argument("--replace", action="store_true", help="allow replacing existing live DB files (with .bak)")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.verify_only and args.into_live is not None:
        parser.error("--verify-only cannot be combined with --into-live")
    if args.into_live is not None and args.output_dir is not None:
        parser.error("--into-live and --output-dir are mutually exclusive")
    if args.into_live is None and args.output_dir is None and not args.verify_only:
        parser.error("--output-dir is required unless --verify-only is used")
    if args.replace and args.into_live is None:
        parser.error("--replace is only valid with --into-live")
    if args.confirm_live and args.into_live is None:
        parser.error("--confirm-live is only valid with --into-live")

    try:
        if args.into_live is not None:
            return run_live(args)
        if args.verify_only:
            return run_verify_only(args)
        return run_isolated(args)
    except RestoreError as exc:
        print(f"restore error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"restore error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
