#!/usr/bin/env python3
"""Tell IndexNow search engines (Bing, Yandex, Seznam…) that Sightline pages changed.

ChatGPT search and Microsoft Copilot answer from Bing's index, so a ping after a
deploy gets new or edited public pages (for example the /connect/<assistant>
guides) recrawled in hours instead of weeks.

Reads the live sitemap, so it only submits pages that are really published.

    python scripts/indexnow_submit.py            # dry run: print the URLs
    python scripts/indexnow_submit.py --submit   # send them to api.indexnow.org

Run it after the deploy that publishes the change, not before: the key file
must already be served at https://<host>/<key>.txt.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from blueprints.site_bp import INDEXNOW_KEY  # noqa: E402
from config import SITE_URL  # noqa: E402

ENDPOINT = "https://api.indexnow.org/indexnow"
_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


def sitemap_urls(base: str) -> list[str]:
    with urllib.request.urlopen(f"{base}/sitemap.xml", timeout=20) as resp:  # noqa: S310 - our own host
        root = ET.fromstring(resp.read())
    return [loc.text.strip() for loc in root.findall("sm:url/sm:loc", _NS) if loc.text]


def payload(base: str, urls: list[str]) -> dict:
    return {
        "host": urlparse(base).netloc,
        "key": INDEXNOW_KEY,
        "keyLocation": f"{base}/{INDEXNOW_KEY}.txt",
        "urlList": urls,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--submit", action="store_true", help="send to IndexNow (default: dry run)")
    parser.add_argument("--base", default=SITE_URL.rstrip("/"), help="site origin (default: SITE_URL)")
    args = parser.parse_args()

    base = args.base.rstrip("/")
    if urlparse(base).scheme not in ("http", "https"):
        parser.error("--base must be an http(s) origin")
    urls = sitemap_urls(base)
    print(f"{len(urls)} URLs from {base}/sitemap.xml")
    for url in urls:
        print(f"  {url}")
    if not args.submit:
        print("Dry run. Re-run with --submit to send.")
        return 0

    body = json.dumps(payload(base, urls)).encode()
    req = urllib.request.Request(  # noqa: S310 - fixed https endpoint
        ENDPOINT, data=body, method="POST", headers={"Content-Type": "application/json; charset=utf-8"}
    )
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - fixed https endpoint
        print(f"IndexNow answered HTTP {resp.status} (200/202 = accepted)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
