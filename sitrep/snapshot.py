"""
sitrep/snapshot.py — Versioned publication input snapshots & draft/publish lifecycle (A09 M4).

Guarantees:
1. Reproducibility: every publication input records its cutoff timestamp,
   time window, sorted evidence report IDs, indicator keys, and deterministic
   SHA-256 `input_digest`.
2. Duplicate-safe reruns: rerunning the same publication window with identical
   inputs returns the existing snapshot (`duplicate_skipped=True`) instead of
   creating duplicate artifacts.
3. Late corrections: if new/corrected evidence arrives for the same window,
   a new revision (`revision + 1`) is recorded with `supersedes_snapshot_id`.
4. Draft vs. published separation: drafts live under `<base>/drafts/` and
   published manifests under `<base>/published/`; promoting a revision marks
   any prior published revision `superseded` without deleting historical links.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = "a09.snapshot.v1"


def _slug(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")
    return cleaned or "global"


def compute_input_digest(
    publication_key: str,
    evidence_report_ids: list[int | str],
    indicator_keys: list[str],
) -> str:
    """Deterministic SHA-256[:16] digest independent of input ordering."""
    canonical = {
        "publication_key": publication_key,
        "evidence_report_ids": sorted({str(x) for x in evidence_report_ids if str(x).strip()}),
        "indicator_keys": sorted({str(x) for x in indicator_keys if str(x).strip()}),
    }
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


@dataclass
class PublicationSnapshot:
    snapshot_id: str
    publication_key: str
    kind: str
    country: str
    date_from: str
    date_to: str
    cutoff_at: str
    evidence_report_ids: list[str]
    indicator_keys: list[str]
    input_digest: str
    status: str = "draft"
    revision: int = 1
    supersedes_snapshot_id: str | None = None
    artifact_paths: dict[str, str] = field(default_factory=dict)
    correction_note: str = ""
    schema_version: str = SCHEMA_VERSION

    def to_dict(self) -> dict:
        return asdict(self)


def build_sitrep_snapshot(
    *,
    country: str,
    date_from: str | None,
    date_to: str | None,
    evidence_report_ids: list[int | str],
    indicator_keys: list[str] | None = None,
    artifact_paths: dict[str, str] | None = None,
    cutoff_at: str | None = None,
    kind: str = "sitrep",
    correction_note: str = "",
) -> PublicationSnapshot:
    """Build a canonical draft PublicationSnapshot from SITREP or bulletin inputs."""
    d_from = (date_from or "open").strip()
    d_to = (date_to or "latest").strip()
    pub_key = f"{_slug(kind)}:{_slug(country)}:{d_from}:{d_to}"
    norm_reports = sorted({str(r) for r in (evidence_report_ids or []) if str(r).strip()})
    norm_indicators = sorted({str(k) for k in (indicator_keys or []) if str(k).strip()})
    digest = compute_input_digest(pub_key, norm_reports, norm_indicators)
    cutoff = cutoff_at or datetime.now(UTC).isoformat()
    snap_id = f"{_slug(kind)}_{_slug(country)}_{d_from}_{d_to}_{digest[:8]}"
    return PublicationSnapshot(
        snapshot_id=snap_id,
        publication_key=pub_key,
        kind=kind,
        country=country,
        date_from=d_from,
        date_to=d_to,
        cutoff_at=cutoff,
        evidence_report_ids=norm_reports,
        indicator_keys=norm_indicators,
        input_digest=digest,
        status="draft",
        revision=1,
        artifact_paths=dict(artifact_paths or {}),
        correction_note=correction_note,
    )


class SnapshotRegistry:
    """File-backed draft/published snapshot store under `output/snapshots/`."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = Path(base_dir)
        self.drafts_dir = self.base_dir / "drafts"
        self.published_dir = self.base_dir / "published"
        self.index_path = self.base_dir / "index.json"

    def _ensure_dirs(self) -> None:
        self.drafts_dir.mkdir(parents=True, exist_ok=True)
        self.published_dir.mkdir(parents=True, exist_ok=True)

    def _load_index(self) -> dict:
        if not self.index_path.exists():
            return {"schema_version": SCHEMA_VERSION, "by_key": {}, "snapshots": {}}
        try:
            return json.loads(self.index_path.read_text(encoding="utf-8"))
        except Exception:
            return {"schema_version": SCHEMA_VERSION, "by_key": {}, "snapshots": {}}

    def _save_index(self, index: dict) -> None:
        self._ensure_dirs()
        tmp = self.index_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(index, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.index_path)

    def record_draft(self, snapshot: PublicationSnapshot) -> tuple[PublicationSnapshot, bool]:
        """Record a draft snapshot.

        Returns `(snapshot, duplicate_skipped)`.
        If an existing snapshot for `publication_key` has the exact same
        `input_digest`, returns that existing snapshot with `duplicate_skipped=True`.
        If the digest differs (late correction), increments `revision` and sets
        `supersedes_snapshot_id`.
        """
        self._ensure_dirs()
        index = self._load_index()
        by_key = index.setdefault("by_key", {})
        snapshots = index.setdefault("snapshots", {})

        existing_ids: list[str] = by_key.get(snapshot.publication_key, [])
        for sid in reversed(existing_ids):
            meta = snapshots.get(sid)
            if meta and meta.get("input_digest") == snapshot.input_digest:
                loaded = self.get(sid)
                if loaded is not None:
                    return loaded, True

        if existing_ids:
            latest_id = existing_ids[-1]
            latest_meta = snapshots.get(latest_id, {})
            snapshot.revision = int(latest_meta.get("revision", 1)) + 1
            snapshot.supersedes_snapshot_id = latest_id
            snapshot.snapshot_id = f"{snapshot.snapshot_id}_r{snapshot.revision}"

        snapshot.status = "draft"
        draft_file = self.drafts_dir / f"{snapshot.snapshot_id}.json"
        draft_file.write_text(json.dumps(snapshot.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")

        existing_ids.append(snapshot.snapshot_id)
        by_key[snapshot.publication_key] = existing_ids
        snapshots[snapshot.snapshot_id] = {
            "publication_key": snapshot.publication_key,
            "input_digest": snapshot.input_digest,
            "status": "draft",
            "revision": snapshot.revision,
            "supersedes_snapshot_id": snapshot.supersedes_snapshot_id,
            "path": str(draft_file),
        }
        self._save_index(index)
        return snapshot, False

    def promote_to_published(self, snapshot_id: str) -> PublicationSnapshot:
        """Promote a draft snapshot to published, superseding any prior published revision."""
        self._ensure_dirs()
        index = self._load_index()
        snapshots = index.setdefault("snapshots", {})
        meta = snapshots.get(snapshot_id)
        if not meta:
            raise KeyError(f"Unknown snapshot_id: {snapshot_id}")

        snap = self.get(snapshot_id)
        if snap is None:
            raise FileNotFoundError(f"Snapshot file missing for {snapshot_id}")
        if snap.status == "published":
            return snap

        # Mark any previous published revision for the same key as superseded (keep files intact!)
        pub_key = snap.publication_key
        for other_id in index.get("by_key", {}).get(pub_key, []):
            if other_id == snapshot_id:
                continue
            other_meta = snapshots.get(other_id)
            if other_meta and other_meta.get("status") == "published":
                other_snap = self.get(other_id)
                if other_snap is not None:
                    other_snap.status = "superseded"
                    other_path = Path(other_meta["path"])
                    other_path.write_text(
                        json.dumps(other_snap.to_dict(), indent=2, ensure_ascii=False),
                        encoding="utf-8",
                    )
                other_meta["status"] = "superseded"

        snap.status = "published"
        pub_file = self.published_dir / f"{snap.snapshot_id}.json"
        pub_file.write_text(json.dumps(snap.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")

        # Remove draft copy once promoted so draft & published dirs stay strictly separated
        old_path = Path(meta["path"])
        if old_path.exists() and old_path.parent == self.drafts_dir:
            old_path.unlink()

        meta["status"] = "published"
        meta["path"] = str(pub_file)
        self._save_index(index)
        return snap

    def get(self, snapshot_id: str) -> PublicationSnapshot | None:
        index = self._load_index()
        meta = index.get("snapshots", {}).get(snapshot_id)
        if not meta:
            return None
        path = Path(meta["path"])
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return PublicationSnapshot(**data)

    def list_by_key(self, publication_key: str) -> list[PublicationSnapshot]:
        index = self._load_index()
        out = []
        for sid in index.get("by_key", {}).get(publication_key, []):
            snap = self.get(sid)
            if snap is not None:
                out.append(snap)
        return out
