#!/usr/bin/env python3
"""
byok_smoke.py — End-to-end BYOK smoke test against a running Sightline.

Verifies the full bring-your-own-key chain with a REAL provider key:

  1. baseline model catalog (server credential)
  2. POST /api/credentials — provider validation + encrypted storage
  3. GET /api/credentials — status echo without ever returning the key
  4. GET /api/agent/api/chat/models — catalog filtered by the provider
  5. POST /api/agent/chat (premium model) — full agent turn streamed over
     the user's key; done event must carry credential=byok:openrouter
  6. POST /api/credentials/validate — stored key still valid
  7. DELETE /api/credentials — catalog reverts to the server view

Usage (dev server with DEV_AUTH_BYPASS on loopback, or pass a token):

    OPENROUTER_TEST_KEY=sk-or-... .venv/bin/python scripts/byok_smoke.py
    .venv/bin/python scripts/byok_smoke.py --base-url http://127.0.0.1:5001 \
        --token <firebase-id-token>

Prints a PASS/FAIL checklist and exits non-zero if any step fails.
The stored credential is always removed in the cleanup step.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

import requests

DEFAULT_BASE = "http://127.0.0.1:5001"
RESULTS: list[tuple[str, bool, str]] = []


def _dotenv_values(path: str) -> dict:
    """Minimal .env reader (no dependency) — keys never printed."""
    vals: dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                vals[key.strip()] = value.strip().strip("'\"")
    except OSError:
        pass
    return vals


def record(step: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((step, ok, detail))
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {step}" + (f" — {detail}" if detail else ""))


def headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"} if token else {}


def main() -> int:
    parser = argparse.ArgumentParser(description="BYOK end-to-end smoke test")
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--token", default="", help="Firebase ID token (dev bypass: omit)")
    parser.add_argument("--provider", default="openrouter")
    parser.add_argument("--model", default="gpt-4o", help="premium catalog key to exercise")
    parser.add_argument(
        "--key",
        default="",
        help="API key; defaults to OPENROUTER_TEST_KEY / OPENROUTER_API_KEY env",
    )
    args = parser.parse_args()

    base = args.base_url.rstrip("/")
    # Key lookup order: --key / env / repo .env (never printed anywhere)
    api_key = args.key or os.getenv("OPENROUTER_TEST_KEY") or os.getenv("OPENROUTER_API_KEY", "")
    if not api_key:
        env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
        dot = _dotenv_values(env_path)
        api_key = dot.get("OPENROUTER_TEST_KEY") or dot.get("OPENROUTER_API_KEY", "")
    hdrs = headers(args.token)

    if not api_key:
        print("No provider key: set OPENROUTER_TEST_KEY or pass --key", file=sys.stderr)
        return 2

    # 0. Server up? (health may legitimately be 503 "degraded" when e.g. the
    # singleton model is down — reachability is what we verify here.)
    try:
        health = requests.get(f"{base}/api/health", timeout=10)
        record("0. server reachable", health.status_code in (200, 503), f"health={health.status_code}")
        if health.status_code not in (200, 503):
            return 1
    except requests.RequestException as exc:
        record("0. server reachable", False, str(exc))
        return 1

    try:
        # 1. Baseline catalog (server credential, no stored key yet)
        r = requests.get(f"{base}/api/agent/api/chat/models", headers=hdrs, timeout=30)
        ok = r.status_code == 200 and r.json().get("credential") is None
        record("1. baseline catalog (no credential)", ok, f"http={r.status_code}")

        # 2. Connect the key (provider-side validation + AES-256 storage)
        r = requests.post(
            f"{base}/api/credentials",
            headers={**hdrs, "Content-Type": "application/json"},
            json={"provider": args.provider, "api_key": api_key},
            timeout=30,
        )
        ok = r.status_code == 201
        body = r.text
        record("2. credential accepted", ok, f"http={r.status_code}")
        if not ok:
            print(f"    response: {body[:300]}")
            return 1
        if api_key in body:
            record("2b. key never echoed back", False, "plaintext key in response!")
            return 1
        record("2b. key never echoed back", True)

        # 3. Status echo
        r = requests.get(f"{base}/api/credentials", headers=hdrs, timeout=30)
        cred = r.json().get("credential") if r.status_code == 200 else None
        record(
            "3. status shows connection",
            bool(cred) and cred.get("provider") == args.provider,
            f"last4=…{cred.get('key_last4') if cred else '—'}",
        )

        # 4. Catalog filtered + premium unlocked
        r = requests.get(f"{base}/api/agent/api/chat/models", headers=hdrs, timeout=30)
        data = r.json() if r.status_code == 200 else {}
        record(
            "4. catalog reflects credential",
            data.get("credential", {}).get("provider") == args.provider and args.model in data.get("custom", {}),
            f"http={r.status_code}",
        )

        # 5. Full chat turn on the user's key (premium model bypasses the gate)
        r = requests.post(
            f"{base}/api/agent/chat",
            headers={**hdrs, "Content-Type": "application/json"},
            json={"message": "Reply with exactly: BYOK SMOKE OK", "model": args.model},
            stream=True,
            timeout=180,
        )
        tokens, done = [], {}
        if r.status_code == 200:
            for line in r.iter_lines(decode_unicode=True):
                if not line or not line.startswith("data: "):
                    continue
                try:
                    evt = json.loads(line[6:])
                except json.JSONDecodeError:
                    continue
                if evt.get("type") == "token":
                    tokens.append(evt.get("text", ""))
                elif evt.get("type") == "done":
                    done = evt
                elif evt.get("type") == "error":
                    done = {"error": evt.get("text", ""), "code": evt.get("code", "")}
        answer = "".join(tokens)
        if "error" in done:
            record("5. chat turn on user key", False, f"{done.get('code')}: {done.get('error')}")
        else:
            ok = bool(answer) and done.get("credential") == f"byok:{args.provider}"
            record(
                "5. chat turn on user key",
                ok,
                f"credential={done.get('credential')} chars={len(answer)}",
            )

        # 6. Re-validation of the stored key
        r = requests.post(f"{base}/api/credentials/validate", headers=hdrs, timeout=30)
        record("6. stored key revalidates", r.status_code == 200 and r.json().get("valid") is True)
    finally:
        # 7. Disconnect — always, even after failures (nothing stored → still OK)
        try:
            r = requests.delete(f"{base}/api/credentials", headers=hdrs, timeout=30)
            deleted = r.json().get("deleted") if r.status_code == 200 else None
            record("7. disconnect (cleanup)", r.status_code == 200, f"deleted={deleted}")
            r = requests.get(f"{base}/api/agent/api/chat/models", headers=hdrs, timeout=30)
            record(
                "7b. catalog reverted to server",
                r.status_code == 200 and r.json().get("credential") is None,
            )
        except requests.RequestException as exc:
            record("7. disconnect (cleanup)", False, str(exc))

    failures = [step for step, ok, _ in RESULTS if not ok]
    print(f"\n{len(RESULTS) - len(failures)}/{len(RESULTS)} steps passed")
    if failures:
        print("FAILED: " + ", ".join(failures))
        return 1
    print("BYOK chain fully verified.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
