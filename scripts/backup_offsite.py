#!/usr/bin/env python3
"""Encrypted offsite (Cloudflare R2) upload for nightly backup manifests.

Contract (A03 storage/recovery remediation, design section 3):

* ``upload_manifest(manifest, backup_dir, env, encryptor=None)`` reads the
  manifest produced by ``scripts/backup_run.py``, encrypts every artifact whose
  manifest ``status`` is ``"ok"`` with gpg symmetric AES256, and uploads the
  ciphertext plus the plaintext manifest to
  ``<R2_BACKUP_PREFIX>/<run_id>/...`` on the configured S3-compatible endpoint.
  It returns the ``offsite`` block (``status``, ``reason``, ``objects``,
  ``bytes_uploaded``) that the caller stores in the manifest.
* ``--prune`` deletes run-id prefixes older than ``R2_BACKUP_RETENTION_DAYS``
  (default 30), never the current run and never the newest run.
* Missing configuration yields ``status="not_configured"``; that is not an
  error. Secrets are only read from the supplied env mapping and are never
  printed or embedded in reasons/error messages.

Key layout::

    <prefix>/<run_id>/<artifact>.gpg           encrypted file or tar.gz artifact
    <prefix>/<run_id>/<directory>.tar.gz.gpg   encrypted directory snapshot (tarred
                                               with members rooted at ".")
    <prefix>/<run_id>/manifest.json            plaintext manifest (no secrets);
                                               written only when every artifact
                                               of the run uploaded

Read side (``--list-runs`` and ``--fetch RUN_ID|latest``): listing prints the
runs newest first. Fetch validates the run id and the manifest (run id, safe
artifact names), refuses a non-empty, symlinked or non-directory output dir,
downloads and decrypts every ``status="ok"`` object into the output dir
(directories come back as ``<name>.tar.gz`` for ``scripts/restore_backup.py``),
and writes ``manifest.json`` last with mode 600. A failed fetch removes what it
created. Fetch and list work without ``R2_BACKUP_ENABLED``.

Principle: **offsite must not break the local backup.** Every configuration,
gpg, boto3 and network problem is caught and reported through the returned
status (plus ``failures`` entries appended to the manifest with
``stage="offsite"``) instead of being raised. No plaintext artifact ever leaves
the host, and temporary plaintext/ciphertext files are always removed. boto3 is
imported lazily so a host without it can still run the local-only backup path.

CLI::

    python3 scripts/backup_offsite.py --manifest PATH --backup-dir DIR \\
        [--dry-run] [--env-file PATH] [--prune]
    python3 scripts/backup_offsite.py --list-runs [--env-file PATH]
    python3 scripts/backup_offsite.py --fetch RUN_ID|latest --output-dir DIR \\
        [--env-file PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

GPG_BIN = "gpg"
RUN_ID_FORMAT = "%Y%m%dT%H%M%SZ"
DEFAULT_PREFIX = "sightline-backups"
DEFAULT_RETENTION_DAYS = 30
ARTIFACT_SECTIONS = ("stores", "directories", "files")
REQUIRED_ENV_KEYS = (
    "R2_ACCESS_KEY_ID",
    "R2_SECRET_ACCESS_KEY",
    "R2_BUCKET",
    "R2_ENDPOINT_URL",
    "BACKUP_ENCRYPTION_KEY",
)
ERROR_LIMIT = 500
MANIFEST_NAME = "manifest.json"
FETCH_DIR_PREFIX = ".fetch-"

Encryptor = Callable[[Path, Path, str], None]


@dataclass(frozen=True)
class OffsiteConfig:
    """Offsite settings resolved from an env mapping; never logged."""

    access_key_id: str
    secret_access_key: str
    bucket: str
    endpoint_url: str
    prefix: str
    retention_days: int
    encryption_key: str

    def object_key(self, run_id: str, name: str) -> str:
        return f"{self.prefix}/{run_id}/{name}"


@dataclass(frozen=True)
class PlannedArtifact:
    """One manifest artifact selected for offsite upload."""

    store: str
    section: str
    artifact: str
    path: Path
    exists: bool

    @property
    def name(self) -> str:
        """Artifact file name used in the object key and temp files."""
        return Path(self.artifact).name


def load_config(env: Mapping[str, str], *, require_enabled: bool = True) -> tuple[OffsiteConfig | None, str]:
    """Resolve offsite settings from an env mapping.

    Returns ``(config, "")`` when offsite is enabled and complete, otherwise
    ``(None, reason)``. The reason names the missing keys but never echoes their
    values. ``require_enabled=False`` (listing and fetch) skips the
    ``R2_BACKUP_ENABLED`` switch but still requires complete settings.
    """
    if require_enabled:
        enabled = str(env.get("R2_BACKUP_ENABLED", "")).strip().lower() == "true"
        if not enabled:
            return None, "R2_BACKUP_ENABLED is not true"
    missing = [key for key in REQUIRED_ENV_KEYS if not str(env.get(key, "")).strip()]
    if missing:
        return None, "missing offsite configuration: " + ", ".join(missing)
    prefix = str(env.get("R2_BACKUP_PREFIX", "")).strip().strip("/") or DEFAULT_PREFIX
    return (
        OffsiteConfig(
            access_key_id=str(env["R2_ACCESS_KEY_ID"]).strip(),
            secret_access_key=str(env["R2_SECRET_ACCESS_KEY"]).strip(),
            bucket=str(env["R2_BUCKET"]).strip(),
            endpoint_url=str(env["R2_ENDPOINT_URL"]).strip(),
            prefix=prefix,
            retention_days=_parse_retention(env.get("R2_BACKUP_RETENTION_DAYS")),
            encryption_key=str(env["BACKUP_ENCRYPTION_KEY"]),
        ),
        "",
    )


def read_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv-style file into a plain mapping (no shell evaluation)."""
    values: dict[str, str] = {}
    for raw_line in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        name, separator, value = line.partition("=")
        if not separator:
            continue
        name = name.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name:
            values[name] = value
    return values


def build_plan(manifest: Mapping[str, object], backup_dir: Path) -> list[PlannedArtifact]:
    """Flatten ``stores``/``directories``/``files`` into uploadable artifacts.

    Only entries with ``status == "ok"`` are selected, and only artifacts that
    resolve inside ``backup_dir`` (no manifest-driven path traversal).
    """
    base = Path(backup_dir).resolve()
    plan: list[PlannedArtifact] = []
    for section in ARTIFACT_SECTIONS:
        entries = manifest.get(section)
        if not isinstance(entries, Mapping):
            continue
        for store, entry in entries.items():
            if not isinstance(entry, Mapping):
                continue
            if entry.get("status") != "ok":
                continue
            artifact = entry.get("artifact")
            if not isinstance(artifact, str) or not artifact:
                continue
            path = _resolve_artifact(base, artifact)
            if path is None:
                continue
            plan.append(
                PlannedArtifact(
                    store=str(store),
                    section=section,
                    artifact=artifact,
                    path=path,
                    exists=path.exists(),
                )
            )
    return plan


def _object_name(section: str, artifact: str) -> str:
    """Object name under the run prefix for one manifest artifact.

    Directory snapshots (artifact names not ending in ``.tar.gz``) are uploaded as
    a gzipped tar, so they get ``<name>.tar.gz.gpg``; every other artifact is
    encrypted as-is and gets ``<name>.gpg``. Upload, dry-run and fetch share it.
    """
    name = Path(artifact).name
    if section == "directories" and not name.endswith(".tar.gz"):
        return f"{name}.tar.gz.gpg"
    return f"{name}.gpg"


def _selection_errors(manifest: Mapping[str, object], backup_dir: Path) -> list[tuple[str, str]]:
    """Report ``status="ok"`` entries that cannot be selected for upload."""
    base = Path(backup_dir).resolve()
    errors: list[tuple[str, str]] = []
    for section in ARTIFACT_SECTIONS:
        entries = manifest.get(section)
        if not isinstance(entries, Mapping):
            continue
        for store, entry in entries.items():
            if not isinstance(entry, Mapping) or entry.get("status") != "ok":
                continue
            artifact = entry.get("artifact")
            if not isinstance(artifact, str) or not artifact:
                errors.append((str(store), "manifest entry has no artifact name"))
            elif _resolve_artifact(base, artifact) is None:
                errors.append((str(store), f"{artifact}: artifact path is outside the backup directory"))
    return errors


def upload_manifest(
    manifest: dict[str, object] | Path | str,
    backup_dir: Path,
    env: Mapping[str, str],
    encryptor: Encryptor | None = None,
    *,
    prune: bool = False,
) -> dict[str, object]:
    """Encrypt and upload a manifest's artifacts; return the ``offsite`` block.

    ``manifest`` is normally the in-memory dict built by ``backup_run.py``; a
    path to the manifest JSON is also accepted for convenience. ``encryptor`` is
    an injection point for tests (``encryptor(src, dst, key)``); by default gpg
    is used and a real decrypt round-trip is verified before any upload.

    This function never raises: failures are appended to ``manifest["failures"]``
    (when a dict is supplied) with ``stage="offsite"`` and reported through
    ``status="failed"``.
    """
    config, reason = load_config(env)
    if config is None:
        return _offsite_block("not_configured", reason)
    try:
        return _execute_upload(manifest, Path(backup_dir), config, encryptor, prune)
    except Exception as exc:  # last-resort guard: never break the local backup
        return _offsite_block("failed", _sanitize(f"unexpected offsite error: {exc}", config.encryption_key))


def main(argv: list[str] | None = None) -> int:
    """CLI entry point; prints the offsite block as JSON. Exit 0 unless failed."""
    parser = argparse.ArgumentParser(description="Encrypted offsite upload, listing and fetch of nightly backups.")
    parser.add_argument(
        "--manifest", type=Path, default=None, help="path to the backup manifest JSON (upload, dry-run)"
    )
    parser.add_argument(
        "--backup-dir", type=Path, default=None, help="directory holding the manifest artifacts (upload, dry-run)"
    )
    parser.add_argument("--dry-run", action="store_true", help="report the upload plan without encrypting or uploading")
    parser.add_argument("--env-file", type=Path, help="dotenv-style file with R2_* / BACKUP_ENCRYPTION_KEY")
    parser.add_argument("--prune", action="store_true", help="delete run prefixes older than the retention window")
    parser.add_argument("--list-runs", action="store_true", help="print the offsite runs as JSON, newest first")
    parser.add_argument(
        "--fetch", default=None, metavar="RUN_ID|latest", help="download and decrypt one run into --output-dir"
    )
    parser.add_argument(
        "--output-dir", type=Path, default=None, help="empty directory for --fetch (created with mode 700)"
    )
    args = parser.parse_args(argv)

    if args.list_runs and args.fetch is not None:
        parser.error("--list-runs and --fetch are mutually exclusive")
    if args.list_runs or args.fetch is not None:
        if args.dry_run or args.prune:
            parser.error("--dry-run and --prune cannot be combined with --list-runs or --fetch")
        if args.fetch is not None and args.output_dir is None:
            parser.error("--fetch requires --output-dir")
        return _main_read_side(args)
    if args.manifest is None:
        parser.error("--manifest is required for upload and --dry-run")
    if args.backup_dir is None:
        parser.error("--backup-dir is required for upload and --dry-run")
    if args.dry_run:
        missing = _missing_dependencies()
        if missing:
            return _emit(_dependency_block(missing))

    try:
        manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return _emit(_offsite_block("failed", f"cannot read manifest: {exc}"))

    env: dict[str, str] = {}
    if args.env_file is not None:
        try:
            env = read_env_file(args.env_file)
        except (OSError, UnicodeDecodeError) as exc:
            return _emit(_offsite_block("failed", f"cannot read env file: {exc}"))
    # Process environment wins over the optional env file (12-factor style).
    env = {**env, **os.environ}

    try:
        if args.dry_run:
            result = _dry_run(manifest, args.backup_dir, env)
        else:
            result = upload_manifest(manifest, args.backup_dir, env, prune=args.prune)
    except Exception as exc:  # CLI must fail with a JSON status, not a traceback
        return _emit(_offsite_block("failed", f"unexpected offsite error: {exc}"))
    return _emit(result)


def _dependency_block(missing: list[str]) -> dict[str, object]:
    return _offsite_block("failed", "missing dependencies: " + ", ".join(missing))


def _cli_env(env_file: Path | None) -> dict[str, str]:
    """Env file values with the process environment taking precedence."""
    values: dict[str, str] = read_env_file(env_file) if env_file is not None else {}
    return {**values, **os.environ}


def _main_read_side(args: argparse.Namespace) -> int:
    """``--list-runs`` and ``--fetch``: work without R2_BACKUP_ENABLED."""
    # Listing needs boto3 only; fetching also decrypts, so it needs gpg.
    missing = _missing_dependencies(require_gpg=args.fetch is not None)
    if missing:
        return _emit(_dependency_block(missing))
    try:
        env = _cli_env(args.env_file)
    except (OSError, UnicodeDecodeError) as exc:
        return _emit(_offsite_block("failed", f"cannot read env file: {exc}"))
    if args.fetch is not None:
        return _emit(fetch_run(env, args.output_dir, args.fetch))
    config, reason = load_config(env, require_enabled=False)
    if config is None:
        return _emit(_offsite_block("failed", reason))
    try:
        listing = _run_listing(_s3_client(config), config)
    except Exception as exc:  # CLI must fail with a JSON status, not a traceback
        return _emit(_offsite_block("failed", _sanitize(f"listing failed: {exc}", config.encryption_key)))
    print(json.dumps(listing, indent=2, sort_keys=True))
    return 0


def _emit(result: dict[str, object]) -> int:
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result.get("status") != "failed" else 1


def _execute_upload(
    manifest: dict[str, object] | Path | str,
    backup_path: Path,
    config: OffsiteConfig,
    encryptor: Encryptor | None,
    prune: bool,
) -> dict[str, object]:
    if isinstance(manifest, (str, Path)):
        try:
            manifest = json.loads(Path(manifest).read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _offsite_block("failed", _sanitize(f"cannot read manifest: {exc}", config.encryption_key))
    if not isinstance(manifest, dict):
        return _offsite_block("failed", "manifest is not a JSON object")

    failures: list[dict[str, str]] = []
    try:
        run_id = _validate_run_id(manifest.get("run_id"))
    except ValueError as exc:
        _record_failure(manifest, failures, "manifest", str(exc), config.encryption_key)
        return _offsite_block("failed", failures[0]["error"])

    if not backup_path.is_dir():
        message = f"backup directory does not exist: {backup_path}"
        _record_failure(manifest, failures, "manifest", message, config.encryption_key)
        return _offsite_block("failed", failures[0]["error"])

    # Loudly record ok-artifacts that cannot be selected (missing artifact name
    # or a path escaping the backup directory) instead of silently omitting them.
    for store, message in _selection_errors(manifest, backup_path):
        _record_failure(manifest, failures, store, message, config.encryption_key)

    plan = _order_plan(build_plan(manifest, backup_path))
    objects: list[dict[str, object]] = []
    try:
        workspace = tempfile.TemporaryDirectory(prefix=".offsite-", dir=str(backup_path))
    except OSError as exc:
        message = f"cannot create offsite workspace: {exc}"
        _record_failure(manifest, failures, "manifest", message, config.encryption_key)
        return _offsite_block("failed", failures[0]["error"])

    with workspace as workspace_name:
        workdir = Path(workspace_name)
        os.chmod(workdir, 0o700)
        client: object | None = None
        verified = not plan
        aborted = False
        for index, item in enumerate(plan):
            if not item.exists:
                _record_failure(
                    manifest, failures, item.store, f"{item.artifact}: artifact missing on disk", config.encryption_key
                )
                continue
            source: Path | None = None
            encrypted = workdir / f"{index:03d}-{item.name}.gpg"
            try:
                source = _prepare_source(item, workdir)
                (encryptor or _gpg_encrypt)(source, encrypted, config.encryption_key)
                if not encrypted.is_file():
                    raise RuntimeError("encryption produced no output file")
                os.chmod(encrypted, 0o600)
                if not verified:
                    _verify_roundtrip(source, encrypted, config.encryption_key, workdir, encryptor)
                    verified = True
                if client is None:
                    try:
                        client = _s3_client(config)
                    except Exception as exc:
                        _record_failure(
                            manifest,
                            failures,
                            item.store,
                            f"offsite client unavailable: {exc}",
                            config.encryption_key,
                        )
                        # Without a client nothing can be uploaded: abort rather
                        # than re-encrypt the remaining artifacts for nothing.
                        aborted = True
                        break
                object_key = config.object_key(run_id, _object_name(item.section, item.artifact))
                sha256 = _sha256_file(encrypted)
                size = encrypted.stat().st_size
                client.upload_file(str(encrypted), config.bucket, object_key)
                objects.append({"store": item.store, "key": object_key, "sha256": sha256, "bytes": size})
            except Exception as exc:
                _record_failure(manifest, failures, item.store, f"{item.artifact}: {exc}", config.encryption_key)
                if not verified:
                    # The encryption pipeline could not be proven on its first
                    # artifact: abort before anything is uploaded.
                    aborted = True
                    break
            finally:
                encrypted.unlink(missing_ok=True)
                if source is not None and source != item.path:
                    source.unlink(missing_ok=True)

        if not aborted:
            if client is None:
                try:
                    client = _s3_client(config)
                except Exception as exc:
                    client = None
                    _record_failure(
                        manifest,
                        failures,
                        "manifest",
                        f"offsite client unavailable: {exc}",
                        config.encryption_key,
                    )
            # manifest.json marks a run as complete, so it is written only when every
            # artifact of this call uploaded; a partial run stays without a manifest.
            if client is not None and not failures:
                try:
                    objects.append(_upload_manifest_object(client, config, run_id, manifest, workdir))
                except Exception as exc:
                    _record_failure(manifest, failures, "manifest", f"manifest.json: {exc}", config.encryption_key)
            # Retention only runs after a clean upload phase: deleting old offsite
            # runs while this run is incomplete, or is recorded as failed, would
            # reduce the recovery surface instead of improving it.
            if client is not None and prune and not failures and manifest.get("status") != "failed":
                try:
                    _prune_older_runs(client, config, run_id)
                except Exception as exc:
                    _record_failure(manifest, failures, "offsite-prune", f"prune failed: {exc}", config.encryption_key)

    bytes_uploaded = sum(int(obj["bytes"]) for obj in objects)
    if failures:
        return {
            "status": "failed",
            "reason": _summarize(failures),
            "objects": objects,
            "bytes_uploaded": bytes_uploaded,
        }
    return {
        "status": "ok",
        "reason": "" if plan else "no artifacts with status=ok; only the manifest was uploaded",
        "objects": objects,
        "bytes_uploaded": bytes_uploaded,
    }


def _dry_run(manifest: Mapping[str, object], backup_dir: Path, env: Mapping[str, str]) -> dict[str, object]:
    config, reason = load_config(env)
    if config is None:
        return _offsite_block("not_configured", reason)
    try:
        run_id = _validate_run_id(manifest.get("run_id"))
    except ValueError as exc:
        return _offsite_block("failed", _sanitize(str(exc), config.encryption_key))
    plan = build_plan(manifest, backup_dir)
    existing = [item for item in plan if item.exists]
    missing = len(plan) - len(existing)
    objects = [
        {
            "store": item.store,
            "key": config.object_key(run_id, _object_name(item.section, item.artifact)),
            "sha256": "",
            "bytes": _plain_size(item),
        }
        for item in existing
    ]
    reason_text = f"dry-run: {len(existing)} artifact(s) and manifest.json would be uploaded"
    if missing:
        reason_text += f"; {missing} artifact(s) with status=ok missing on disk"
    result = _offsite_block("skipped", reason_text, objects)
    result["bytes_uploaded"] = 0
    return result


def _offsite_block(
    status: str,
    reason: str = "",
    objects: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    items = list(objects or [])
    return {
        "status": status,
        "reason": reason,
        "objects": items,
        "bytes_uploaded": sum(int(obj["bytes"]) for obj in items),
    }


def _parse_retention(value: object) -> int:
    try:
        days = int(str(value).strip())
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    return days if days > 0 else DEFAULT_RETENTION_DAYS


def _validate_run_id(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("manifest is missing run_id")
    run_id = value.strip()
    try:
        datetime.strptime(run_id, RUN_ID_FORMAT)
    except ValueError as exc:
        raise ValueError(f"manifest run_id does not match {RUN_ID_FORMAT}: {run_id}") from exc
    return run_id


def _resolve_artifact(base: Path, artifact: str) -> Path | None:
    candidate = Path(artifact)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        resolved = candidate.resolve()
    except OSError:
        return None
    if resolved == base or not resolved.is_relative_to(base):
        return None
    return resolved


def _order_plan(plan: list[PlannedArtifact]) -> list[PlannedArtifact]:
    """Order artifacts so the cheapest file is first (used for gpg round-trip)."""

    def sort_key(item: PlannedArtifact) -> tuple[int, int, str]:
        if not item.exists:
            return (2, 0, item.artifact)
        if item.path.is_file():
            return (0, _plain_size(item), item.artifact)
        return (1, 0, item.artifact)

    return sorted(plan, key=sort_key)


def _plain_size(item: PlannedArtifact) -> int:
    try:
        return item.path.stat().st_size if item.path.is_file() else 0
    except OSError:
        return 0


def _prepare_source(item: PlannedArtifact, workdir: Path) -> Path:
    """Return the plaintext path to encrypt; directories are tarred to a temp file."""
    if item.path.is_dir():
        archive_path = workdir / f"{item.name}.tar.gz"
        with tarfile.open(archive_path, "w:gz") as archive:
            # Members are rooted at "." so the restore tool can hash the tree
            # exactly like the directory it came from.
            archive.add(item.path, arcname=".")
        os.chmod(archive_path, 0o600)
        return archive_path
    if not item.path.is_file():
        raise RuntimeError("artifact is neither a regular file nor a directory")
    return item.path


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _run_gpg(arguments: list[str], passphrase: str) -> None:
    process = subprocess.run(  # fixed argv, shell=False
        [GPG_BIN, *arguments],
        input=passphrase.encode("utf-8"),
        capture_output=True,
        check=False,
    )
    if process.returncode != 0:
        detail = _sanitize(process.stderr.decode("utf-8", "replace"), passphrase)[:300]
        raise RuntimeError(f"gpg exited with {process.returncode}: {detail}")


def _gpg_encrypt(source: Path, target: Path, passphrase: str) -> None:
    _run_gpg(
        [
            "--batch",
            "--yes",
            "--quiet",
            "--symmetric",
            "--cipher-algo",
            "AES256",
            "--passphrase-fd",
            "0",
            "--output",
            str(target),
            str(source),
        ],
        passphrase,
    )
    os.chmod(target, 0o600)


def _gpg_decrypt(source: Path, target: Path, passphrase: str) -> None:
    """Decrypt one gpg symmetric file; the passphrase goes through stdin only."""
    _run_gpg(
        [
            "--batch",
            "--quiet",
            "--yes",
            "--decrypt",
            "--passphrase-fd",
            "0",
            "--output",
            str(target),
            str(source),
        ],
        passphrase,
    )


def _verify_roundtrip(
    source: Path,
    encrypted: Path,
    passphrase: str,
    workdir: Path,
    encryptor: Encryptor | None,
) -> None:
    """Verify one encrypted artifact before the first upload."""
    if not encrypted.is_file() or encrypted.stat().st_size == 0:
        raise RuntimeError("encryptor produced an empty file")
    if encryptor is not None:
        # Injected encryptor: it is a trusted test double, so there is nothing
        # production-shaped to decrypt with gpg.
        return
    expected = _sha256_file(source)
    descriptor, decrypted_name = tempfile.mkstemp(prefix="decrypt-", dir=workdir)
    os.close(descriptor)
    decrypted = Path(decrypted_name)
    try:
        _gpg_decrypt(encrypted, decrypted, passphrase)
        actual = _sha256_file(decrypted)
    finally:
        decrypted.unlink(missing_ok=True)
    if actual != expected:
        raise RuntimeError("decrypted content does not match the source artifact")


def _s3_client(config: OffsiteConfig) -> object:
    """Create the S3 client lazily; boto3 is never imported for local-only runs."""
    # Newer botocore adds default CRC checksums that R2 does not need; only send
    # them when a request requires one. Set before boto3 is imported.
    os.environ.setdefault("AWS_REQUEST_CHECKSUM_CALCULATION", "when_required")
    os.environ.setdefault("AWS_RESPONSE_CHECKSUM_VALIDATION", "when_required")
    import boto3  # noqa: PLC0415

    return boto3.client(
        "s3",
        endpoint_url=config.endpoint_url,
        aws_access_key_id=config.access_key_id,
        aws_secret_access_key=config.secret_access_key,
    )


def _upload_manifest_object(
    client: object,
    config: OffsiteConfig,
    run_id: str,
    manifest: Mapping[str, object],
    workdir: Path,
) -> dict[str, object]:
    payload = (json.dumps(manifest, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    local_path = workdir / "manifest.json"
    object_key = config.object_key(run_id, "manifest.json")
    try:
        local_path.write_bytes(payload)
        os.chmod(local_path, 0o600)
        client.upload_file(str(local_path), config.bucket, object_key)
    finally:
        local_path.unlink(missing_ok=True)
    return {
        "store": "manifest",
        "key": object_key,
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
    }


def _list_keys(client: object, config: OffsiteConfig) -> list[str]:
    keys: list[str] = []
    token: str | None = None
    prefix = f"{config.prefix}/"
    while True:
        kwargs: dict[str, object] = {"Bucket": config.bucket, "Prefix": prefix}
        if token:
            kwargs["ContinuationToken"] = token
        response = client.list_objects_v2(**kwargs)
        for entry in response.get("Contents") or []:
            key = entry.get("Key")
            if key:
                keys.append(str(key))
        if not response.get("IsTruncated"):
            return keys
        token = response.get("NextContinuationToken")
        if not token:
            return keys


def _group_runs(keys: Iterable[str], prefix: str) -> tuple[dict[str, datetime], dict[str, list[str]]]:
    """Group object keys by run-id prefix (``<prefix><run_id>/...``).

    Keys outside the prefix, keys without a run-id segment (``source-pdfs/...``,
    ``latest.json``) and keys whose first segment is not a run id are ignored.
    """
    runs: dict[str, datetime] = {}
    keys_by_run: dict[str, list[str]] = {}
    for key in keys:
        if not key.startswith(prefix):
            continue
        remainder = key[len(prefix) :]
        if "/" not in remainder:
            continue
        head = remainder.split("/", 1)[0]
        try:
            run_at = datetime.strptime(head, RUN_ID_FORMAT).replace(tzinfo=UTC)
        except ValueError:
            continue
        runs[head] = run_at
        keys_by_run.setdefault(head, []).append(key)
    return runs, keys_by_run


def _prune_older_runs(client: object, config: OffsiteConfig, current_run_id: str) -> list[str]:
    """Delete run-id prefixes older than the retention window; keep current/newest."""
    runs, keys_by_run = _group_runs(_list_keys(client, config), f"{config.prefix}/")
    if not runs:
        return []
    newest_run_id = max(runs, key=runs.__getitem__)
    cutoff = datetime.now(UTC) - timedelta(days=config.retention_days)
    deleted: list[str] = []
    for run_id in sorted(runs):
        if run_id in (current_run_id, newest_run_id) or runs[run_id] >= cutoff:
            continue
        # Manifest first: an interrupted prune must not leave a run that looks complete.
        manifest_key = config.object_key(run_id, "manifest.json")
        for key in sorted(keys_by_run[run_id], key=lambda key: (key != manifest_key, key)):
            client.delete_object(Bucket=config.bucket, Key=key)
            deleted.append(key)
    return deleted


def _missing_dependencies(*, require_gpg: bool = True) -> list[str]:
    """Host dependencies that are unavailable: the boto3 package and the gpg binary."""
    missing: list[str] = []
    try:
        import boto3  # noqa: F401, PLC0415
    except ImportError:
        missing.append("boto3 Python package")
    if require_gpg and shutil.which(GPG_BIN) is None:
        missing.append("gpg binary")
    return missing


def _is_run_id(value: str) -> bool:
    try:
        datetime.strptime(value, RUN_ID_FORMAT)
    except ValueError:
        return False
    return True


def _safe_name(value: object) -> bool:
    """True for one plain path component: no separators, NUL, empty, '.' or '..'.

    Leading dots are allowed (``.last_daily_run_<ts>`` is a real artifact).
    """
    return (
        isinstance(value, str)
        and value not in {"", ".", ".."}
        and "/" not in value
        and "\\" not in value
        and "\x00" not in value
    )


def _run_listing(client: object, config: OffsiteConfig) -> list[dict[str, object]]:
    """Runs under the prefix, newest first, with object counts and manifest presence."""
    keys = _list_keys(client, config)
    runs, keys_by_run = _group_runs(keys, f"{config.prefix}/")
    present = set(keys)
    return [
        {
            "run_id": run_id,
            "objects": len(keys_by_run[run_id]),
            "has_manifest": config.object_key(run_id, MANIFEST_NAME) in present,
        }
        for run_id in sorted(runs, reverse=True)
    ]


@dataclass(frozen=True)
class FetchItem:
    """One object to download and decrypt during fetch."""

    store: str
    object_name: str
    local_name: str


def _fetch_plan(manifest: Mapping[str, object]) -> list[FetchItem]:
    """Select the ``status="ok"`` artifacts and refuse unsafe names before any download."""
    items: list[FetchItem] = []
    local_names: set[str] = set()
    for section in ARTIFACT_SECTIONS:
        entries = manifest.get(section) or {}
        if not isinstance(entries, Mapping):
            raise ValueError(f"manifest section {section!r} is not an object")
        for store, entry in entries.items():
            if not isinstance(entry, Mapping) or entry.get("status") != "ok":
                continue
            artifact = entry.get("artifact")
            if not _safe_name(artifact) or artifact == MANIFEST_NAME:
                raise ValueError(f"unsafe artifact name for {section}/{store}: {artifact!r}")
            object_name = _object_name(section, str(artifact))
            if not _safe_name(object_name):
                raise ValueError(f"unsafe object name for {section}/{store}: {object_name!r}")
            local_name = str(artifact)
            if section == "directories" and not local_name.endswith(".tar.gz"):
                local_name += ".tar.gz"
            if local_name == MANIFEST_NAME or local_name in local_names:
                raise ValueError(f"artifact name collides for {section}/{store}: {local_name!r}")
            local_names.add(local_name)
            items.append(FetchItem(store=str(store), object_name=object_name, local_name=local_name))
    return items


def _download_manifest(
    client: object,
    config: OffsiteConfig,
    run_id: str,
    workdir: Path,
) -> tuple[bytes, dict[str, object]]:
    """Download one run's manifest.json; returns the raw bytes and the parsed object."""
    target = workdir / f"manifest-{run_id}.json"
    client.download_file(config.bucket, config.object_key(run_id, MANIFEST_NAME), str(target))
    raw = target.read_bytes()
    target.unlink(missing_ok=True)
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"manifest.json of run {run_id} is not valid JSON: {exc}") from exc
    if not isinstance(manifest, dict):
        raise ValueError(f"manifest.json of run {run_id} is not a JSON object")
    return raw, manifest


def _select_latest(
    client: object,
    config: OffsiteConfig,
    workdir: Path,
) -> tuple[str, bytes, dict[str, object], str]:
    """Newest run that has a manifest.json and is not recorded as failed."""
    keys = _list_keys(client, config)
    runs, _ = _group_runs(keys, f"{config.prefix}/")
    present = set(keys)
    skipped: list[str] = []
    for run_id in sorted(runs, reverse=True):
        if config.object_key(run_id, MANIFEST_NAME) not in present:
            skipped.append(f"{run_id} (no manifest.json)")
            continue
        raw, manifest = _download_manifest(client, config, run_id, workdir)
        if manifest.get("status") == "failed":
            skipped.append(f"{run_id} (manifest status failed)")
            continue
        note = f"latest run {run_id}"
        if skipped:
            note += "; skipped newer runs: " + ", ".join(skipped)
        return run_id, raw, manifest, note
    raise ValueError("no run with a usable manifest.json was found")


def _prepare_fetch_dir(output_dir: Path) -> Path | None:
    """Validate or create the empty output directory (mode 700).

    Returns the top-most directory this call created (removed again on failure),
    or None when the directory already existed. Refusals happen before anything
    is created or modified.
    """
    if output_dir.is_symlink():
        raise ValueError(f"output dir is a symlink; refusing ambiguous path: {output_dir}")
    if output_dir.exists():
        if not output_dir.is_dir():
            raise ValueError(f"output dir exists and is not a directory: {output_dir}")
        if any(output_dir.iterdir()):
            raise ValueError(f"output dir is not empty; choose an empty directory: {output_dir}")
        os.chmod(output_dir, 0o700)
        return None
    created_top = output_dir
    for parent in output_dir.parents:
        if parent.exists():
            break
        created_top = parent
    output_dir.mkdir(parents=True)
    os.chmod(output_dir, 0o700)
    return created_top


def _discard_fetch_output(output_dir: Path, created_top: Path | None) -> None:
    """Remove everything a failed fetch created; the output dir was empty before it."""
    if created_top is not None:
        shutil.rmtree(created_top, ignore_errors=True)
        return
    if not output_dir.is_dir():
        return
    for child in output_dir.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            child.unlink(missing_ok=True)


def _fetch_objects(config: OffsiteConfig, output_dir: Path, requested: str) -> tuple[str, str, list[str]]:
    """Download and decrypt one run into ``output_dir``; returns (run_id, note, names)."""
    client = _s3_client(config)
    workdir = Path(tempfile.mkdtemp(prefix=FETCH_DIR_PREFIX, dir=str(output_dir)))
    os.chmod(workdir, 0o700)
    try:
        if requested == "latest":
            run_id, raw, manifest, note = _select_latest(client, config, workdir)
        else:
            run_id = requested
            raw, manifest = _download_manifest(client, config, run_id, workdir)
            note = ""
            if manifest.get("status") == "failed":
                note = "run manifest status is failed; restoring it needs restore_backup.py --allow-partial"
        if manifest.get("run_id") != run_id:
            raise ValueError(f"manifest run_id {manifest.get('run_id')!r} does not match requested run {run_id}")
        plan = _fetch_plan(manifest)
        for index, item in enumerate(plan):
            ciphertext = workdir / f"{index:03d}.gpg"
            client.download_file(
                config.bucket,
                config.object_key(run_id, item.object_name),
                str(ciphertext),
            )
            target = output_dir / item.local_name
            _gpg_decrypt(ciphertext, target, config.encryption_key)
            os.chmod(target, 0o600)
            ciphertext.unlink(missing_ok=True)
        manifest_path = output_dir / MANIFEST_NAME
        manifest_path.write_bytes(raw)
        os.chmod(manifest_path, 0o600)
        return run_id, note, [item.local_name for item in plan] + [MANIFEST_NAME]
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def fetch_run(env: Mapping[str, str], output_dir: Path, requested: str) -> dict[str, object]:
    """Download and decrypt one run (or ``latest``) into an empty directory.

    Never raises: every refusal or failure is returned as ``status="failed"``
    after the output directory is cleaned up. Works without R2_BACKUP_ENABLED.
    """
    if requested != "latest" and not _is_run_id(requested):
        return _offsite_block("failed", f"run id must be 'latest' or match {RUN_ID_FORMAT}: {requested!r}")
    config, reason = load_config(env, require_enabled=False)
    if config is None:
        return _offsite_block("failed", reason)
    try:
        created_top = _prepare_fetch_dir(output_dir)
    except (OSError, ValueError) as exc:
        return _offsite_block("failed", _sanitize(str(exc), config.encryption_key))
    try:
        run_id, note, artifacts = _fetch_objects(config, output_dir, requested)
    except Exception as exc:  # last-resort guard: report every fetch failure after cleaning up
        _discard_fetch_output(output_dir, created_top)
        return _offsite_block("failed", _sanitize(f"fetch failed: {exc}", config.encryption_key))
    except BaseException:  # Ctrl-C must not leave decrypted secrets behind
        _discard_fetch_output(output_dir, created_top)
        raise
    return {
        "status": "ok",
        "reason": note,
        "run_id": run_id,
        "output_dir": str(output_dir),
        "artifacts": artifacts,
        "objects": [],
        "bytes_uploaded": 0,
    }


def _record_failure(
    manifest: Mapping[str, object] | dict[str, object],
    failures: list[dict[str, str]],
    store: str,
    error: object,
    secret: str,
) -> None:
    entry = {
        "store": store,
        "stage": "offsite",
        "error": _sanitize(str(error), secret)[:ERROR_LIMIT],
    }
    failures.append(entry)
    if isinstance(manifest, dict):
        recorded = manifest.get("failures")
        if not isinstance(recorded, list):
            recorded = []
            manifest["failures"] = recorded
        recorded.append(entry)


def _summarize(failures: list[dict[str, str]]) -> str:
    parts = [f"{entry['store']}: {entry['error']}" for entry in failures[:3]]
    text = "; ".join(parts)
    if len(failures) > 3:
        text += f"; (+{len(failures) - 3} more)"
    return text[:ERROR_LIMIT]


def _sanitize(text: str, secret: str) -> str:
    if secret:
        text = text.replace(secret, "[redacted]")
    return " ".join(text.split())


if __name__ == "__main__":
    sys.exit(main())
