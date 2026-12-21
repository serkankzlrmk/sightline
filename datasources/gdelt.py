"""
datasources/gdelt.py — GDELT 2.0 DOC news signals for crisis countries (keyless).

GDELT indexes world news every 15 minutes. Its public DOC API allows about one
request every five seconds per client, which is far too slow to call from chat.
This module instead fetches, once an hour, the newest humanitarian-relevant
articles for a short list of countries (``GDELT_COUNTRIES``), stores them in
``indicators.db`` (``news_signals``) and lets the chat tool read them locally.

Every row is ``tier_3_telemetry``: a media signal, never a verified fact.
Rows older than ``GDELT_RETENTION_DAYS`` (default 14) are purged on each run.
Each run is recorded in the run ledger (``source_runs``) as source ``gdelt``.

CLI:
    python -m datasources.gdelt --refresh
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

import datasources.indicators as _ind

logger = logging.getLogger(__name__)

SOURCE_KEY = "gdelt"
LEDGER_SCOPE = "global"
TIER = "tier_3_telemetry"
DOC_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
DEFAULT_COUNTRIES = "SDN,SSD,COD,SOM,ETH,YEM,SYR,AFG,HTI,MMR"
# Humanitarian terms joined to each country name; GDELT needs OR'd terms in parentheses.
TOPIC_TERMS = (
    "humanitarian",
    "displaced",
    "refugees",
    "famine",
    "flood",
    "earthquake",
    "cholera",
    "airstrike",
    "ceasefire",
)
# GDELT resets connections whose User-Agent contains "bot"; keep this one neutral.
USER_AGENT = "Sightline/1.0 (+https://sightlinehumanitarian.com)"
RATE_LIMIT_RETRIES = 2


class GdeltFetchError(RuntimeError):
    """GDELT answered with an error or an unreadable body."""


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError:
        return default
    return max(low, min(value, high))


def _env_float(name: str, default: float, low: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return max(low, value)


def configured_countries() -> tuple[str, ...]:
    raw = os.getenv("GDELT_COUNTRIES", DEFAULT_COUNTRIES) or DEFAULT_COUNTRIES
    return tuple(dict.fromkeys(code.strip().upper() for code in raw.split(",") if code.strip()))


def _country_name(iso3: str) -> str:
    from sitrep.countries import _COUNTRY_TO_ISO3

    return next((name for name, code in _COUNTRY_TO_ISO3.items() if code == iso3), "")


def build_query(country_name: str) -> str:
    return f'"{country_name}" ({" OR ".join(TOPIC_TERMS)})'


def _ensure_schema(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS news_signals (
            article_key    TEXT PRIMARY KEY,
            source         TEXT NOT NULL DEFAULT 'gdelt',
            source_tier    TEXT NOT NULL DEFAULT 'tier_3_telemetry',
            country_iso3   TEXT NOT NULL,
            title          TEXT NOT NULL,
            url            TEXT NOT NULL,
            domain         TEXT NOT NULL DEFAULT '',
            language       TEXT NOT NULL DEFAULT '',
            source_country TEXT NOT NULL DEFAULT '',
            seen_at        TEXT NOT NULL,
            fetched_at     TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_news_signals_country ON news_signals(country_iso3, seen_at)")
    conn.commit()


def _seen_at(value: str) -> str:
    """GDELT ``seendate`` (20261221T061500Z) to ISO 8601 UTC; empty when unreadable."""
    try:
        return datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).isoformat()
    except (TypeError, ValueError):
        return ""


def _get(params: dict[str, Any], *, sleep: Callable[[float], None], min_interval: float) -> httpx.Response:
    """One DOC request; a 429 or a dropped connection backs off (2x, then 3x ``min_interval``).

    GDELT answers over-limit clients with 429 and sometimes simply resets the
    connection, so both are retried up to ``RATE_LIMIT_RETRIES`` times.
    """
    attempt = 0
    while True:
        try:
            resp = httpx.get(DOC_URL, params=params, timeout=45.0, headers={"User-Agent": USER_AGENT})
        except httpx.TransportError:
            if attempt >= RATE_LIMIT_RETRIES:
                raise
        else:
            if resp.status_code != 429 or attempt >= RATE_LIMIT_RETRIES:
                return resp
        attempt += 1
        sleep(min_interval * (attempt + 1))


def fetch_country(
    iso3: str,
    *,
    hours: int,
    max_records: int,
    now: datetime,
    sleep: Callable[[float], None] = time.sleep,
    min_interval: float = 10.0,
) -> list[dict[str, Any]]:
    """Newest humanitarian-relevant articles for one country in the last ``hours``."""
    name = _country_name(iso3)
    if not name:
        raise GdeltFetchError(f"no country name for {iso3!r}")
    params = {
        "query": build_query(name),
        "mode": "artlist",
        "format": "json",
        "sort": "datedesc",
        "maxrecords": max_records,
        "timespan": f"{hours}h",
    }
    try:
        resp = _get(params, sleep=sleep, min_interval=min_interval)
    except httpx.HTTPError as exc:
        raise GdeltFetchError(f"{type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise GdeltFetchError(f"HTTP {resp.status_code}")
    text = resp.text.strip()
    if not text:
        return []  # GDELT answers an empty body when nothing matched
    try:
        body = json.loads(text)
    except ValueError as exc:
        # GDELT reports query errors as plain text with status 200.
        raise GdeltFetchError(f"unreadable response: {text[:120]}") from exc
    fetched_at = now.isoformat()
    rows = []
    for article in body.get("articles") or []:
        url = str(article.get("url") or "").strip()
        title = " ".join(str(article.get("title") or "").split())
        seen = _seen_at(str(article.get("seendate") or ""))
        if not url or not title or not seen:
            continue
        rows.append(
            {
                "article_key": hashlib.sha256(f"{iso3}|{url}".encode()).hexdigest()[:32],
                "country_iso3": iso3,
                "title": title[:300],
                "url": url[:1000],
                "domain": str(article.get("domain") or "")[:200],
                "language": str(article.get("language") or "")[:40],
                "source_country": str(article.get("sourcecountry") or "")[:80],
                "seen_at": seen,
                "fetched_at": fetched_at,
            }
        )
    return rows


def store(rows: list[dict[str, Any]], *, now: datetime, retention_days: int) -> dict[str, int]:
    conn = _ind.connect()
    try:
        _ensure_schema(conn)
        before = conn.total_changes
        conn.executemany(
            """
            INSERT INTO news_signals (article_key, source, source_tier, country_iso3, title, url, domain,
                                      language, source_country, seen_at, fetched_at)
            VALUES (:article_key, 'gdelt', 'tier_3_telemetry', :country_iso3, :title, :url, :domain,
                    :language, :source_country, :seen_at, :fetched_at)
            ON CONFLICT(article_key) DO UPDATE SET fetched_at = excluded.fetched_at
            """,
            rows,
        )
        upserted = conn.total_changes - before
        cutoff = (now - timedelta(days=retention_days)).isoformat()
        purged = conn.execute("DELETE FROM news_signals WHERE seen_at < ?", (cutoff,)).rowcount
        conn.commit()
        return {"upserted": upserted, "purged": purged}
    finally:
        conn.close()


def _ledger_begin(now: datetime) -> dict[str, Any] | None:
    try:
        from datasources import source_runs

        begin = source_runs.begin_run(SOURCE_KEY, LEDGER_SCOPE, now.strftime("%Y-%m-%dT%H"))
    except Exception as exc:  # noqa: BLE001 — the ledger must never stop a refresh
        logger.warning("gdelt ledger begin failed: %s", exc)
        return None
    return begin


def _ledger_finish(
    begin: dict[str, Any] | None, status: str, *, pages: int, accepted: int, error: str, error_class: str
) -> None:
    if not begin or begin.get("status") != "running":
        return
    try:
        from datasources import source_runs

        source_runs.finish_run(
            begin["run_key"],
            begin["attempt"],
            status,
            error_class=error_class,
            error_detail=error[:500],
            pages=pages,
            accepted=accepted,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("gdelt ledger finish failed: %s", exc)


def refresh(
    countries: tuple[str, ...] | None = None,
    *,
    now: datetime | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Fetch every configured country (spaced to GDELT's rate limit), store, and record the run."""
    now = now or datetime.now(UTC)
    countries = countries or configured_countries()
    hours = _env_int("GDELT_WINDOW_HOURS", 3, 1, 72)
    max_records = _env_int("GDELT_MAX_RECORDS", 25, 1, 250)
    min_interval = _env_float("GDELT_MIN_INTERVAL_S", 10.0, 5.0)
    retention_days = _env_int("GDELT_RETENTION_DAYS", 14, 1, 90)

    begin = _ledger_begin(now)
    if begin is not None and begin.get("status") not in (None, "running"):
        return {"source": SOURCE_KEY, "status": begin.get("status"), "error_class": "lease_held", "accepted": 0}

    rows: list[dict[str, Any]] = []
    failed: dict[str, str] = {}
    for index, iso3 in enumerate(countries):
        if index:
            sleep(min_interval)
        try:
            rows.extend(
                fetch_country(
                    iso3, hours=hours, max_records=max_records, now=now, sleep=sleep, min_interval=min_interval
                )
            )
        except Exception as exc:  # noqa: BLE001 — one country must not sink the run
            logger.warning("GDELT fetch failed for %s: %s", iso3, exc)
            failed[iso3] = str(exc)[:200]

    stats = store(rows, now=now, retention_days=retention_days) if rows or not failed else {"upserted": 0, "purged": 0}
    if failed and len(failed) == len(countries):
        status = "failed"
    elif failed:
        status = "partial"
    elif rows:
        status = "ok"
    else:
        status = "empty"
    error = "; ".join(f"{k}: {v}" for k, v in failed.items())
    # A run that lost some countries but stored the rest delivered fresh data;
    # `country_skipped` keeps it from reading as failing (same rule as WFP).
    error_class = "country_skipped" if status == "partial" else ("upstream" if failed else "")
    _ledger_finish(begin, status, pages=len(countries), accepted=len(rows), error=error, error_class=error_class)
    return {
        "source": SOURCE_KEY,
        "status": status,
        "error_class": error_class,
        "accepted": len(rows),
        "countries": len(countries),
        "failed": failed,
        **stats,
    }


def recent_signals(country_iso3: str, *, hours: int = 48, limit: int = 20, now: datetime | None = None) -> dict:
    """Stored signals for one country, newest first, with the feed's last successful check."""
    now = now or datetime.now(UTC)
    iso3 = (country_iso3 or "").strip().upper()
    hours = max(1, min(int(hours or 48), 24 * 14))
    limit = max(1, min(int(limit or 20), 100))
    conn = _ind.connect()
    try:
        _ensure_schema(conn)
        cutoff = (now - timedelta(hours=hours)).isoformat()
        cur = conn.execute(
            "SELECT title, url, domain, language, source_country, seen_at FROM news_signals "
            "WHERE country_iso3 = ? AND seen_at >= ? ORDER BY seen_at DESC LIMIT ?",
            (iso3, cutoff, limit),
        )
        cols = [c[0] for c in cur.description]
        articles = [dict(zip(cols, row, strict=False)) for row in cur.fetchall()]
    finally:
        conn.close()
    last_success = ""
    try:
        from datasources import source_runs

        state = source_runs.source_state(SOURCE_KEY, LEDGER_SCOPE) or {}
        last_success = state.get("last_success_at", "") or ""
    except Exception:  # noqa: BLE001
        pass
    return {
        "source": "GDELT 2.0 DOC",
        "source_tier": TIER,
        "country_iso3": iso3,
        "window_hours": hours,
        "tracked": iso3 in configured_countries(),
        "last_success_at": last_success,
        "articles": articles,
        "note": (
            "Unverified media signals (tier_3_telemetry): headlines matched by keyword, not checked facts. "
            "Use them as early indications and confirm with ReliefWeb or official sources before stating them."
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh GDELT news signals for the configured countries")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if not args.refresh:
        parser.print_help()
        return 0
    result = refresh()
    logger.info("GDELT signals refreshed: %s", result)
    return 1 if result.get("status") == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
