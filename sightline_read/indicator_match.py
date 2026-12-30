"""
Checks a figure cited to an outside source against the indicator store.

The store is opened read-only and never created here. A figure is confirmed only
when a kept row of the cited source carries the same value, in the same unit
family, and for the same country where the URL leaves the country open.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from urllib.parse import parse_qs, urlsplit

from datasources import indicators as indicator_store
from sightline_read import verify

MatchResult = Literal["confirmed", "country_unclear", "no_match"]

# Tiers a figure may be checked against: tier 3 is only an unverified live signal.
_TIERS = ("tier_1_core", "tier_2_context")
_WINDOW_DAYS = 14
_PLAIN_LIMIT = 100
_HEAD_COUNT_UNITS = ("individuals", "people")
_MONEY_BEFORE = re.compile(r"(?:[$€£]|\b(?:USD|EUR|GBP|US))\s?$", re.IGNORECASE)
_MONEY_AFTER = re.compile(r"\s?(?:[$€£]|(?:USD|EUR|GBP|US\s?dollars?|dollars?|euros?|dolar)\b)", re.IGNORECASE)
_PEOPLE_AFTER = re.compile(
    r"\s?(?:[^\W\d_]+[ -]){0,2}(?:people|persons?|individuals|children|women|men|girls|boys|refugees|IDPs|returnees|"
    r"civilians|deaths|cases|personnes|enfants|réfugiés|personas|kişi|çocuk|mülteci)\b",
    re.IGNORECASE,
)
_NOT_PEOPLE_AFTER = re.compile(
    r"\s?(?:[^\W\d_]+[ -]){0,2}(?:households?|families|homes|houses|shelters|hectares?|acres|tonnes|tons|MT|kg|km|"
    r"litres|liters|meals|doses|kits|ménages|familles|hogares|familias|hane|aile|hektar|ton)\b",
    re.IGNORECASE,
)
_PLAN_PATH = re.compile(r"/plans/\d+")


@dataclass(frozen=True)
class _Row:
    source_key: tuple[str, str, str]
    country: str
    unit: str
    value: float


@dataclass(frozen=True)
class IndicatorTable:
    """Kept indicator rows for a set of cited URLs; see `load`."""

    rows: tuple[_Row, ...]

    def covers(self, url: str) -> bool:
        """Whether the store holds any kept row from `url`."""
        key = _url_key(url)
        return key is not None and any(_same_source(key, row.source_key) for row in self.rows)

    def match(self, url: str, mention: verify.NumberMention, countries: set[str], claim: str = "") -> MatchResult:
        """Whether a claim figure is in the store for `url`.

        `countries` are the ISO3 codes the draft names. A shared URL (no plan id, no
        country in its query) needs exactly one of them; a scoped URL ignores them.
        `claim` is the text `mention` was read from: money never matches a head count, or the reverse.
        """
        if _unverifiable(mention):
            return "no_match"
        key = _url_key(url)
        if key is None:
            return "no_match"
        rows = [row for row in self.rows if _same_source(key, row.source_key)]
        parts = urlsplit(url)
        if _PLAN_PATH.search(parts.path):
            scoped = rows
        else:
            query_values = {value.upper() for values in parse_qs(parts.query).values() for value in values}
            if any(row.country in query_values for row in rows):
                scoped = [row for row in rows if row.country in query_values]
            elif len(countries) != 1:
                return "country_unclear"
            else:
                (country,) = countries
                scoped = [row for row in rows if row.country == country.upper()]
        if any(_figure_matches(mention, row) and _unit_fits(mention, row, claim) for row in scoped):
            return "confirmed"
        return "no_match"


def load(urls: Iterable[str]) -> IndicatorTable | None:
    """Rows of the indicator store that cite one of `urls`; None when the store cannot be read.

    A missing store is None too, and is never created. Kept rows: tier 1 or 2, no admin
    level, a value, not the FTS donor breakdown, and as_of_date within 14 days of the
    newest reading of the same (source, indicator, country, round). A new IOM DTM round
    replaces the one before it, so DTM rounds are not kept apart.
    """
    keys = [key for key in map(_url_key, urls) if key is not None]
    path = Path(indicator_store.db_path())
    if not path.exists():
        return None
    if not keys:
        return IndicatorTable(())
    hosts = sorted({host for host, _, _ in keys})
    host_clause = " OR ".join("instr(lower(source_url), ?) > 0" for _ in hosts)
    conn = None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        rows = conn.execute(
            f"""
            WITH eligible AS (
                SELECT source_url, country_iso3, unit, value, as_of_date, indicator,
                       MAX(as_of_date) OVER (
                           PARTITION BY source, indicator, country_iso3,
                                        CASE source WHEN 'iom_dtm' THEN '' ELSE round END
                       ) AS newest
                FROM indicator_points
                WHERE source_tier IN (?, ?)
                  AND admin_pcode = ''
                  AND value IS NOT NULL
                  AND indicator != ?
                  AND source_url != ''
            )
            SELECT source_url, country_iso3, unit, value
            FROM eligible
            WHERE julianday(as_of_date) >= julianday(newest) - ?
              AND ({host_clause})
            """,
            (
                *_TIERS,
                indicator_store.FTS_DONOR_INDICATOR,
                float(_WINDOW_DAYS),
                *hosts,
            ),
        ).fetchall()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    kept = []
    for source_url, country, unit, value in rows:
        key = _url_key(str(source_url))
        if key is not None:
            kept.append(_Row(source_key=key, country=str(country).upper(), unit=str(unit), value=float(value)))
    return IndicatorTable(tuple(kept))


def _url_key(url: str) -> tuple[str, str, str] | None:
    """(host without www., path without trailing slash, query) of a URL; None when it has no host."""
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if not host:
        return None
    if host.startswith("www."):
        host = host[4:]
    return host, parts.path.rstrip("/"), parts.query


def _same_source(draft: tuple[str, str, str], stored: tuple[str, str, str]) -> bool:
    # A stored query string is significant; a stored URL without one matches any query.
    return draft[0] == stored[0] and draft[1] == stored[1] and (not stored[2] or stored[2] == draft[2])


def _unverifiable(mention: verify.NumberMention) -> bool:
    """A plain figure under 100 (no scale, no percent) is too common to confirm against a store."""
    return not mention.percent and mention.scale == 1 and abs(mention.values[0]) < _PLAIN_LIMIT


def _row_mention(row: _Row) -> verify.NumberMention:
    # Formatted with the decimals the value has; a percent row carries the % sign.
    text = f"{row.value:.6f}".rstrip("0").rstrip(".")
    if row.unit == "percent":
        text += "%"
    mention = verify._mention(verify._NUMBER.search(text))
    # Only the stored reading counts: "1.234" must not also confirm 1234.
    return replace(mention, values=(mention.mantissa * mention.scale,))


def _significant_digits(mention: verify.NumberMention) -> int:
    digits = f"{abs(mention.mantissa):.{mention.decimals}f}".replace(".", "")
    return len(digits.lstrip("0"))


def _unit_fits(mention: verify.NumberMention, row: _Row, claim: str) -> bool:
    """False when the claim names money and the row counts people, or the claim names people and the row does not."""
    if mention.percent or not claim:
        return True
    before, after = claim[max(0, mention.start - 5) : mention.start], claim[mention.end : mention.end + 60]
    if _MONEY_BEFORE.search(before) or _MONEY_AFTER.match(after):
        return row.unit not in _HEAD_COUNT_UNITS
    if row.unit in _HEAD_COUNT_UNITS:
        return _NOT_PEOPLE_AFTER.match(after) is None
    return _PEOPLE_AFTER.match(after) is None


def _figure_matches(mention: verify.NumberMention, row: _Row) -> bool:
    if row.value < 0 or mention.percent != (row.unit == "percent"):
        return False
    kind = verify.match_kind(mention, _row_mention(row), "")
    if kind == "rounded":
        return _significant_digits(mention) >= 2
    return kind == "exact"
