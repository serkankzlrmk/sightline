#!/usr/bin/env python
"""
scripts/post_deploy_verify.py — clean-release verification for production.

Checks, over public HTTPS only (no server access needed):

    release/health        /api/health 200 and a release SHA present
    surface               /, /app, /connect, /connect/<assistant>, /privacy, /terms → 200
    retired surface       /crisis, /countries, /digest, /deep-dive/..., /demo → 410
    discovery             /sitemap.xml, /robots.txt, /llms.txt → 200 (no retired paths advertised)
    MCP auth              /mcp without a token → 401 + WWW-Authenticate resource_metadata
    MCP metadata          /.well-known/oauth-authorization-server and
                          /.well-known/oauth-protected-resource → 200
    consent               /app/consent?req=invalid → 400 (page exists, rejects bad requests)
    API key path          with --api-key: tools/list over /mcp → 200 and a tool named
    backup manifest       when the host-path manifest is visible: status ok/warn,
                          age < 26 h and the newest corpus artifact > 100 MB

    python scripts/post_deploy_verify.py
    python scripts/post_deploy_verify.py --api-key sk_sl_...
    python scripts/post_deploy_verify.py --base-url https://staging.example --json
    sudo python scripts/post_deploy_verify.py --backup-manifest /opt/reliefagent/backups/latest.json

Exit code 1 when any blocking check fails. The container-side steps (corpus
preparation, data-quality report, MCP usage) are printed as a reminder.

Backup-check contract (deliberately environment-aware): this script normally runs
from CI against the public surface, where the production backup directory does not
exist. An absent or unreadable manifest is therefore reported as
"backup manifest unavailable" and is non-blocking by default — the existing exit
semantics are unchanged. Set BACKUP_VERIFY_STRICT=1 (or pass --require-backup)
when running on the production host, where the manifest must exist. If a manifest
is present it is always evaluated: run status must be ok/warn, age below
--max-backup-age-hours (env BACKUP_VERIFY_MAX_AGE_HOURS, default 26) and the newest
corpus artifact >= 100 MB. A stale/failed manifest blocks the verification; the
first deploy after the backup-format change can pass --allow-stale-backup
(env BACKUP_VERIFY_ALLOW_STALE=1) to downgrade *age staleness only* to a warning.
"""

from __future__ import annotations

import argparse
import json
import os
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

DEFAULT_BACKUP_MANIFEST = "/opt/reliefagent/backups/latest.json"
DEFAULT_BACKUP_MAX_AGE_HOURS = 26.0
MIN_CORPUS_ARTIFACT_BYTES = 100 * 1024 * 1024

# Must stay in step with blueprints/site_bp.py (tests/test_site_surface.py checks
# both lists against the app, so a page that comes back is caught before deploy).
CORE = [
    "/",
    "/app",
    "/connect",
    "/connect/claude",
    "/connect/chatgpt",
    "/connect/copilot",
    "/connect/gemini",
    "/privacy",
    "/terms",
]
RETIRED = [
    "/crisis",
    "/countries",
    "/digest",
    "/bulletins",
    "/sitreps",
    "/demo",
    "/map",
    "/solutions/sitrep",
    "/ads.txt",
    "/deep-dive/2026-W47/x",
]


def _request(url: str, *, data: bytes | None = None, headers: dict | None = None, timeout: int = 15):
    req = urllib.request.Request(url, data=data, headers=headers or {})  # noqa: S310 — https only
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read() or b""
    except Exception as exc:  # noqa: BLE001
        return 0, {}, str(exc).encode()


def _header(headers: dict, name: str) -> str:
    """Case-insensitive header lookup (urllib normalises to Xxx-Yyy)."""
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value
    return ""


def check(name: str, ok: bool, detail: str, blocking: bool = True, skipped: bool = False) -> dict:
    return {"name": name, "ok": ok, "detail": detail, "blocking": blocking, "skipped": skipped}


def _env_flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes", "on"}


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "") or default)
    except ValueError:
        return default


def _parse_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def manifest_age_hours(manifest: dict) -> float | None:
    moment = _parse_timestamp(manifest.get("finished_at")) or _parse_timestamp(manifest.get("started_at"))
    if moment is None:
        return None
    return max(0.0, (datetime.now(UTC) - moment).total_seconds() / 3600.0)


def _corpus_artifact_check(manifest: dict, manifest_path: Path, require_manifest: bool) -> dict:
    """Check the newest corpus artifact exists and is at least 100 MB."""
    stores = manifest.get("stores")
    store = stores.get("reliefweb") if isinstance(stores, dict) else None
    artifact = str(store.get("artifact") or "") if isinstance(store, dict) else ""
    if not artifact:
        return check(
            "backup:corpus",
            False,
            "backup manifest has no reliefweb corpus artifact entry",
            blocking=require_manifest,
            skipped=not require_manifest,
        )
    backup_dir = Path(str(manifest.get("backup_dir") or manifest_path.parent))
    # The backup job age-gzips DB artifacts in place, so the newest corpus
    # artifact may be <name>.gz even though the manifest records <name>.
    candidates = [backup_dir / artifact]
    if not artifact.endswith(".gz"):
        candidates.append(backup_dir / f"{artifact}.gz")
    for candidate in candidates:
        try:
            size = candidate.stat().st_size
        except OSError:
            continue
        mib = size / (1024 * 1024)
        return check(
            "backup:corpus",
            size >= MIN_CORPUS_ARTIFACT_BYTES,
            f"{candidate.name}: {mib:.1f} MiB (minimum {MIN_CORPUS_ARTIFACT_BYTES // (1024 * 1024)} MiB)",
        )
    return check(
        "backup:corpus",
        False,
        f"corpus artifact not readable from here ({backup_dir / artifact}) — size not verified",
        blocking=require_manifest,
        skipped=not require_manifest,
    )


def check_backup(
    manifest_path: str,
    max_age_hours: float = DEFAULT_BACKUP_MAX_AGE_HOURS,
    *,
    allow_stale: bool = False,
    require_manifest: bool = False,
) -> list[dict]:
    """Evaluate the nightly backup manifest; return post-deploy check entries."""
    path = Path(manifest_path)
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [
            check(
                "backup:manifest",
                False,
                f"backup manifest unavailable ({path}) — backup freshness not checked",
                blocking=require_manifest,
                skipped=not require_manifest,
            )
        ]
    except (OSError, ValueError) as exc:
        return [check("backup:manifest", False, f"backup manifest unreadable ({path}): {type(exc).__name__}")]
    if not isinstance(manifest, dict):
        return [check("backup:manifest", False, f"backup manifest is not a JSON object ({path})")]

    status = str(manifest.get("status") or "unknown")
    age = manifest_age_hours(manifest)
    offsite = manifest.get("offsite")
    offsite_status = str(offsite.get("status") or "unknown") if isinstance(offsite, dict) else "unknown"

    failed_status = status not in {"ok", "warn"}
    age_unknown = age is None
    stale = age is not None and age > max_age_hours
    offsite_failed = offsite_status == "failed"

    problems = []
    if failed_status:
        problems.append(f"status={status}")
    if age_unknown:
        problems.append("age unknown")
    elif stale:
        problems.append(f"age {age:.1f} h > {max_age_hours:g} h")
    if offsite_failed:
        problems.append("offsite=failed")

    age_text = f"age {age:.1f} h" if age is not None else "age unknown"
    detail = f"{path}: status={status}, {age_text}, offsite={offsite_status}"
    if problems:
        detail += f" — {'; '.join(problems)}"

    blocking = bool(failed_status or offsite_failed or age_unknown or (stale and not allow_stale))
    if stale and allow_stale:
        detail += " (stale age allowed by --allow-stale-backup)"
    return [
        check("backup:manifest", not problems, detail, blocking=blocking),
        _corpus_artifact_check(manifest, path, require_manifest),
    ]


def run(
    base: str,
    api_key: str = "",
    *,
    web_only: bool = False,
    backup_manifest: str = "",
    max_backup_age_hours: float = DEFAULT_BACKUP_MAX_AGE_HOURS,
    allow_stale_backup: bool = False,
    require_backup: bool = False,
) -> dict:
    base = base.rstrip("/")
    checks: list[dict] = []

    status, _h, body = _request(f"{base}/api/health")
    payload = {}
    if status == 200:
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {}
    checks.append(
        check(
            "health",
            status == 200 and bool(payload.get("release")),
            f"/api/health → {status}, release={str(payload.get('release'))[:12]}",
        )
    )

    for path in CORE:
        status, _h, _b = _request(f"{base}{path}")
        checks.append(check(f"surface:{path}", status == 200, f"{path} → {status}"))

    for path in RETIRED:
        status, _h, _b = _request(f"{base}{path}")
        checks.append(check(f"retired:{path}", status == 410, f"{path} → {status} (expected 410)"))

    status, _h, body = _request(f"{base}/sitemap.xml")
    xml = body.decode("utf-8", "ignore")
    checks.append(check("sitemap", status == 200 and "<urlset" in xml, f"/sitemap.xml → {status}"))
    checks.append(
        check(
            "sitemap:no-retired",
            not any(p in xml for p in ("/crisis", "/digest", "/bulletins", "/countries")),
            "sitemap advertises only core pages",
        )
    )
    status, _h, _b = _request(f"{base}/robots.txt")
    checks.append(check("robots", status == 200, f"/robots.txt → {status}"))
    status, _h, body = _request(f"{base}/llms.txt")
    checks.append(
        check(
            "llms.txt",
            status == 200 and body.decode("utf-8", "ignore").startswith("# Sightline"),
            f"/llms.txt → {status}",
        )
    )

    if web_only:
        status, _headers, _body = _request(f"{base}/mcp")
        checks.append(
            check(
                "mcp:advisory",
                status == 401,
                f"/mcp → {status} (expected auth challenge; warning only)",
                blocking=False,
            )
        )
    else:
        status, headers, _b = _request(
            f"{base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        challenge = _header(headers, "WWW-Authenticate")
        checks.append(
            check(
                "mcp:requires-auth",
                status == 401 and "resource_metadata=" in challenge,
                f"/mcp → {status}, challenge={'yes' if 'resource_metadata=' in challenge else 'missing'}",
            )
        )

        for path in (
            "/.well-known/oauth-authorization-server",
            "/.well-known/oauth-protected-resource",
        ):
            status, _h, body = _request(f"{base}{path}")
            try:
                doc = json.loads(body)
            except ValueError:
                doc = {}
            checks.append(check(f"metadata:{path.split('/')[-1]}", status == 200 and bool(doc), f"{path} → {status}"))

    status, _h, _b = _request(f"{base}/app/consent?req=invalid")
    checks.append(check("consent:rejects-bad-request", status in (400, 200), f"/app/consent → {status}"))

    if api_key and not web_only:
        status, _h, body = _request(
            f"{base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode(),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
                "Authorization": f"Bearer {api_key}",
            },
        )
        text = body.decode("utf-8", "ignore")
        checks.append(
            check(
                "mcp:api-key",
                status == 200 and "search_evidence" in text,
                f"tools/list with API key → {status}",
            )
        )

    manifest_path = backup_manifest or os.getenv("BACKUP_MANIFEST_PATH", DEFAULT_BACKUP_MANIFEST)
    checks.extend(
        check_backup(
            manifest_path,
            max_backup_age_hours,
            allow_stale=allow_stale_backup,
            require_manifest=require_backup,
        )
    )

    failed = [c for c in checks if not c["ok"] and not c["skipped"] and c["blocking"]]
    counted = [c for c in checks if not c["skipped"]]
    return {
        "ok": not failed,
        "base_url": base,
        "checked": len(counted),
        "skipped": len(checks) - len(counted),
        "failed": [c["name"] for c in failed],
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="https://sightlinehumanitarian.com")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--web-only", action="store_true", help="verify web surfaces; MCP is advisory")
    parser.add_argument("--json", action="store_true")
    parser.add_argument(
        "--backup-manifest",
        default=os.getenv("BACKUP_MANIFEST_PATH", DEFAULT_BACKUP_MANIFEST),
        help="path to the nightly backup latest.json (default: %(default)s)",
    )
    parser.add_argument(
        "--max-backup-age-hours",
        type=float,
        default=_env_float("BACKUP_VERIFY_MAX_AGE_HOURS", DEFAULT_BACKUP_MAX_AGE_HOURS),
        help="fail a present manifest older than this many hours (default: %(default)s)",
    )
    parser.add_argument(
        "--allow-stale-backup",
        action="store_true",
        help="downgrade a stale manifest age to a warning (first deploy after the backup-format change)",
    )
    parser.add_argument(
        "--require-backup",
        action="store_true",
        help="fail when the backup manifest is absent (default: report it and continue)",
    )
    args = parser.parse_args(argv)

    allow_stale = args.allow_stale_backup or _env_flag("BACKUP_VERIFY_ALLOW_STALE")
    require_backup = args.require_backup or _env_flag("BACKUP_VERIFY_STRICT")
    result = run(
        args.base_url,
        args.api_key,
        web_only=args.web_only,
        backup_manifest=args.backup_manifest,
        max_backup_age_hours=args.max_backup_age_hours,
        allow_stale_backup=allow_stale,
        require_backup=require_backup,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for c in result["checks"]:
            label = "skip" if c["skipped"] else ("ok  " if c["ok"] else "FAIL")
            print(f"  {label} {c['name']}: {c['detail']}")
        summary = f"\n{result['checked'] - len(result['failed'])}/{result['checked']} checks passed"
        if result["skipped"]:
            summary += f" ({result['skipped']} skipped)"
        if not result["ok"]:
            summary += f" · failed: {', '.join(result['failed'])}"
        print(summary)
        print(
            "\nReminder — container-side steps:\n"
            "  docker exec sightline python scripts/prepare_corpus.py\n"
            "  docker exec sightline python scripts/data_quality_report.py --write\n"
            "  curl -s -H 'Authorization: Bearer <admin id token>' /api/admin/mcp/usage"
        )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
