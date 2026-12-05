#!/usr/bin/env python3
"""Operator status check for the nightly backup manifest.

Used by alerting, the deploy gate and the runbook:

    python3 scripts/backup_status.py [--manifest PATH] [--max-age-hours N] [--json]

Exit codes: 0 = fresh and ok/warn, 1 = missing/failed/stale, 2 = usage error.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_MANIFEST = "/opt/reliefagent/backups/latest.json"


def read_manifest(path: Path) -> dict:
    payload = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("manifest is not a JSON object")
    return payload


def manifest_age_hours(manifest: dict) -> float | None:
    raw = manifest.get("finished_at") or manifest.get("started_at")
    if not raw:
        return None
    try:
        moment = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return max(0.0, (datetime.now(UTC) - moment).total_seconds() / 3600.0)


def check(manifest: dict, max_age_hours: float) -> tuple[bool, str]:
    status = manifest.get("status")
    age = manifest_age_hours(manifest)
    if status not in {"ok", "warn"}:
        failed = [item.get("store") for item in manifest.get("failures", []) if isinstance(item, dict)]
        return False, f"backup status={status} (failed stores: {failed or 'unknown'})"
    if age is None:
        return False, "backup manifest has no parseable finished_at/started_at"
    if age > max_age_hours:
        return False, f"backup is stale: {age:.1f} h old (limit {max_age_hours:.0f} h)"
    offsite = manifest.get("offsite") or {}
    if offsite.get("status") == "failed":
        return False, f"offsite upload failed: {offsite.get('reason', 'unknown')}"
    return True, f"backup ok: status={status} age={age:.1f} h run={manifest.get('run_id')}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=Path(DEFAULT_MANIFEST))
    parser.add_argument("--max-age-hours", type=float, default=26.0)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    payload: dict = {"manifest": str(args.manifest), "ok": False, "detail": ""}
    try:
        manifest = read_manifest(args.manifest)
    except FileNotFoundError:
        payload["detail"] = f"backup manifest missing: {args.manifest}"
    except (OSError, ValueError) as exc:
        payload["detail"] = f"cannot read backup manifest: {type(exc).__name__}: {exc}"
    else:
        ok, detail = check(manifest, args.max_age_hours)
        payload.update(
            {
                "ok": ok,
                "detail": detail,
                "status": manifest.get("status"),
                "run_id": manifest.get("run_id"),
                "age_hours": manifest_age_hours(manifest),
                "offsite": (manifest.get("offsite") or {}).get("status"),
            }
        )

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(payload["detail"])
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
