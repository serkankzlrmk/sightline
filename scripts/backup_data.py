#!/usr/bin/env python3
"""Create consistent SQLite/Chroma backups locally.

DEPRECATED for production: the nightly host job now runs ``scripts/backup_run.py``
(SQLite online backups + checksummed manifest + encrypted offsite upload; see
docs/SRE_RUNBOOK.md). This script keeps the older manifest format for local/dev
use and is not scheduled anywhere. Do not wire it into cron alongside backup_run.py.
For offsite copies use ``scripts/backup_run.py``; this script never uploads anything.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
import tarfile
import tempfile
from datetime import UTC, datetime
from pathlib import Path

import config


def checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def sqlite_snapshot(source: Path, target: Path) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    reader = sqlite3.connect(source)
    writer = sqlite3.connect(target)
    try:
        reader.backup(writer)
        integrity = writer.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        writer.close()
        reader.close()
    if integrity != "ok":
        raise RuntimeError(f"SQLite integrity check failed: {source}: {integrity}")
    return {"source": str(source), "size": target.stat().st_size, "sha256": checksum(target), "integrity": integrity}


def chroma_archive(source: Path, target: Path) -> dict:
    with tarfile.open(target, "w:gz") as archive:
        for path in source.rglob("*"):
            if path.is_file() and "cache" not in path.parts:
                archive.add(path, arcname=Path(source.name) / path.relative_to(source))
    return {"source": str(source), "size": target.stat().st_size, "sha256": checksum(target)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", default="backups")
    args = parser.parse_args()
    backup_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    temp_dir = Path(tempfile.mkdtemp(prefix="sightline-backup-"))
    output = Path(args.output_dir) / backup_id
    try:
        files: list[Path] = []
        manifest = {"backup_id": backup_id, "created_at": datetime.now(UTC).isoformat(), "files": {}}
        for name, source in {"reliefweb.db": Path(config.DB_PATH), "chats.db": Path(config.CHATS_DB_PATH)}.items():
            target = temp_dir / name
            manifest["files"][name] = sqlite_snapshot(source, target)
            files.append(target)
        chroma = temp_dir / "chroma.tar.gz"
        manifest["files"]["chroma.tar.gz"] = chroma_archive(Path(config.CHROMA_DIR), chroma)
        files.append(chroma)
        manifest_path = temp_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        files.append(manifest_path)
        output.mkdir(parents=True, exist_ok=True)
        for path in files:
            shutil.copy2(path, output / path.name)
        print(json.dumps({"backup_id": backup_id, "local_path": str(output)}))
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
