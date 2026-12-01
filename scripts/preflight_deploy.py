#!/usr/bin/env python
"""
scripts/preflight_deploy.py — pre-deploy safety checks.

Runs locally or on the production host before a release:

    python scripts/preflight_deploy.py              # config + filesystem
    python scripts/preflight_deploy.py --remote     # also probe public endpoints
    python scripts/preflight_deploy.py --json

Exit code 1 when a blocking check fails. Non-blocking warnings are listed too,
so a deployment decision is explicit rather than hopeful.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REQUIRED_ENV = {
    "SECRET_KEY": "session/token signing",
    "RELIEFWEB_APPNAME": "report corpus ingestion",
}
RECOMMENDED_ENV = {
    "CREDENTIAL_MASTER_KEY": "BYOK key encryption (auto key file otherwise)",
    "ERRORS_SALT": "stable error fingerprints",
    "SITE_URL": "canonical URLs and OAuth metadata",
}
DANGEROUS_ENV = {
    "MCP_DEV_MODE": "accepts MCP requests without OAuth",
    "DESKTOP_MODE": "bypasses Firebase authentication",
    "DEV_AUTH_BYPASS": "bypasses Firebase authentication",
}


def _check(name: str, ok: bool, detail: str, blocking: bool = True) -> dict:
    return {"name": name, "ok": ok, "detail": detail, "blocking": blocking}


def env_checks() -> list[dict]:
    checks = []
    for key, why in REQUIRED_ENV.items():
        value = os.getenv(key, "").strip()
        checks.append(_check(f"env:{key}", bool(value), why if value else f"missing — {why}"))
    for key, why in RECOMMENDED_ENV.items():
        value = os.getenv(key, "").strip()
        checks.append(_check(f"env:{key}", bool(value), why, blocking=False))
    for key, why in DANGEROUS_ENV.items():
        value = os.getenv(key, "").strip().lower()
        enabled = value in ("1", "true", "yes", "on")
        checks.append(
            _check(
                f"safe:{key}",
                not enabled,
                f"{why} — MUST be off in production" if enabled else "off",
            )
        )
    return checks


def filesystem_checks() -> list[dict]:
    checks = []
    root = Path(__file__).resolve().parents[1]
    for rel, why in (
        ("Caddyfile", "reverse proxy routes"),
        ("deploy/gunicorn.conf.py", "web server config"),
        (".github/workflows/deploy.yml", "release pipeline"),
        ("scripts/prepare_corpus.py", "post-deploy corpus preparation"),
        ("deploy/backup.sh", "volume backups"),
    ):
        path = root / rel
        checks.append(_check(f"file:{rel}", path.exists(), why))

    backups = Path("/opt/reliefagent/backups")
    if backups.exists():
        files = sorted(backups.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)[:3]
        checks.append(
            _check(
                "backups:recent",
                bool(files),
                f"{len(files)} recent entries in {backups}",
                blocking=False,
            )
        )
    disk = shutil.disk_usage("/")
    free_gb = disk.free / 1e9
    checks.append(
        _check(
            "disk:free",
            free_gb >= 2,
            f"{free_gb:.1f} GB free (deploys fail under ~1 GB)",
        )
    )
    data_dir = Path("/opt/reliefagent/data")
    if data_dir.exists():
        env_file = data_dir / ".env"
        checks.append(_check("env_file:present", env_file.exists(), str(env_file), blocking=False))
        key = data_dir / "credential_master.key"
        if key.exists():
            mode = oct(key.stat().st_mode & 0o777)
            checks.append(_check("byok_key:perms", mode == "0o600", f"credential_master.key mode {mode}"))
    return checks


def remote_checks(base: str) -> list[dict]:
    import urllib.error
    import urllib.request

    if not base.startswith(("https://", "http://")):
        return [_check("remote:base_url", False, f"base URL must be http(s): {base}")]

    checks = []
    probes = [
        (f"{base}/api/health", "health"),
        (f"{base}/.well-known/oauth-authorization-server", "oauth metadata"),
        (f"{base}/.well-known/oauth-protected-resource", "resource metadata"),
    ]
    for url, label in probes:
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:  # noqa: S310 — https probe
                checks.append(_check(f"remote:{label}", resp.status == 200, f"{url} → {resp.status}"))
        except Exception as exc:  # noqa: BLE001
            checks.append(_check(f"remote:{label}", False, f"{url} → {exc}"))
    # /mcp must answer 401 (auth challenge) — a 200 would mean dev mode leaked.
    try:
        req = urllib.request.Request(  # noqa: S310 — https probe
            f"{base}/mcp",
            data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        urllib.request.urlopen(req, timeout=10)  # noqa: S310 — https probe
        checks.append(_check("remote:mcp_requires_auth", False, "/mcp answered 200 without a token"))
    except urllib.error.HTTPError as exc:
        ok = exc.code == 401
        checks.append(
            _check(
                "remote:mcp_requires_auth",
                ok,
                f"/mcp → {exc.code}" + ("" if ok else " (expected 401)"),
            )
        )
    except Exception as exc:  # noqa: BLE001
        checks.append(_check("remote:mcp_requires_auth", False, f"/mcp probe failed: {exc}"))
    return checks


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remote", action="store_true", help="probe public endpoints too")
    parser.add_argument(
        "--base-url",
        default=os.getenv("PREFLIGHT_BASE_URL", "https://sightlinehumanitarian.com"),
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    checks = env_checks() + filesystem_checks()
    if args.remote:
        checks += remote_checks(args.base_url)

    blocking_failures = [c for c in checks if not c["ok"] and c["blocking"]]
    warnings = [c for c in checks if not c["ok"] and not c["blocking"]]
    payload = {
        "ok": not blocking_failures,
        "checked": len(checks),
        "blocking_failures": [c["name"] for c in blocking_failures],
        "warnings": [c["name"] for c in warnings],
        "checks": checks,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        for c in checks:
            mark = "ok  " if c["ok"] else ("FAIL" if c["blocking"] else "warn")
            print(f"  {mark} {c['name']}: {c['detail']}")
        print(
            f"\n{len(checks) - len(blocking_failures) - len(warnings)}/{len(checks)} ok · "
            f"{len(blocking_failures)} blocking · {len(warnings)} warning(s)"
        )
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
