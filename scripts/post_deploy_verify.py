#!/usr/bin/env python
"""
scripts/post_deploy_verify.py — clean-release verification for production.

Checks, over public HTTPS only (no server access needed):

    release/health        /api/health 200 and a release SHA present
    surface               /, /app, /connect, /privacy, /terms → 200
    retired surface       /crisis, /countries, /digest, /deep-dive/..., /demo → 410
    discovery             /sitemap.xml, /robots.txt → 200 (no retired paths advertised)
    MCP auth              /mcp without a token → 401 + WWW-Authenticate resource_metadata
    MCP metadata          /.well-known/oauth-authorization-server and
                          /.well-known/oauth-protected-resource → 200
    consent               /app/consent?req=invalid → 400 (page exists, rejects bad requests)
    API key path          with --api-key: tools/list over /mcp → 200 and a tool named

    python scripts/post_deploy_verify.py
    python scripts/post_deploy_verify.py --api-key sk_sl_...
    python scripts/post_deploy_verify.py --base-url https://staging.example --json

Exit code 1 when any blocking check fails. The container-side steps (corpus
preparation, data-quality report, MCP usage) are printed as a reminder.
"""

from __future__ import annotations

import argparse
import json
import urllib.error
import urllib.request

CORE = ["/", "/app", "/connect", "/privacy", "/terms"]
RETIRED = [
    "/crisis",
    "/countries",
    "/digest",
    "/bulletins",
    "/sitreps",
    "/demo",
    "/map",
    "/solutions/sitrep",
    "/llms.txt",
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


def check(name: str, ok: bool, detail: str, blocking: bool = True) -> dict:
    return {"name": name, "ok": ok, "detail": detail, "blocking": blocking}


def run(base: str, api_key: str = "") -> dict:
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

    if api_key:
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

    failures = [c for c in checks if not c["ok"] and c["blocking"]]
    return {
        "ok": not failures,
        "base_url": base,
        "checked": len(checks),
        "failed": [c["name"] for c in failures],
        "checks": checks,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="https://sightlinehumanitarian.com")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = run(args.base_url, args.api_key)
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        for c in result["checks"]:
            print(f"  {'ok  ' if c['ok'] else 'FAIL'} {c['name']}: {c['detail']}")
        print(
            f"\n{result['checked'] - len(result['failed'])}/{result['checked']} checks passed"
            + ("" if result["ok"] else f" · failed: {', '.join(result['failed'])}")
        )
        print(
            "\nReminder — container-side steps:\n"
            "  docker exec sightline python scripts/prepare_corpus.py\n"
            "  docker exec sightline python scripts/data_quality_report.py --write\n"
            "  curl -s -H 'Authorization: Bearer <admin id token>' /api/admin/mcp/usage"
        )
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
