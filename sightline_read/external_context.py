"""
sightline_read.external_context — honest coverage gaps for one country, and the
SITREP section where a client may add context from outside Sightline.

Data only: this module reads the local corpus and returns facts about what the
corpus does and does not cover. It makes no network call and no model call, and
it never writes text that tells the reader what to do.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, NamedTuple

from sightline_read import corpus

SECTION_TITLE = "Context from outside Sightline"
SECTION_NOTICE = "Sightline has not verified the information in this section."
STATUSES = ("searched", "searched_no_results", "not_searched")
STATUS_LINE = "Search status: not_searched"
ITEM_FORMAT = "- Claim [n]. | Publisher: NAME | Published: YYYY-MM-DD | URL: https://..."

STALE_DAYS = 30
THIN_REPORTS = 5
FRESH_DAYS = 3
FRESH_REPORTS = 3

MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


@dataclass(frozen=True)
class TopicRule:
    key: str
    publishers: tuple[str, ...]
    title_terms: tuple[str, ...]
    query: str


# A report matches a topic when its `source` equals one of the publishers, or its
# title contains one of the terms at a word start. Report themes are deliberately
# not used: "Safety and Security" reports are mostly aid-worker safety notices, so
# a theme match would hide a real gap in politics or front-line coverage.
TOPICS: tuple[TopicRule, ...] = (
    TopicRule(
        "political_developments",
        ("UN DPPA", "Security Council Report", "UN SC", "UN SG", "ICG", "SIPRI", "GCR2P"),
        (
            "ceasefire",
            "peace talks",
            "peace process",
            "negotiation",
            "mediation",
            "sanctions",
            "security council",
            "political",
            "election",
        ),
        "politics ceasefire negotiations sanctions",
    ),
    TopicRule(
        "front_lines",
        ("ACLED", "INSO"),
        (
            "front line",
            "frontline",
            "offensive",
            "clashes",
            "airstrike",
            "air strike",
            "drone strike",
            "drone attack",
            "shelling",
            "hostilities",
            "fighting",
            "siege",
        ),
        "front lines fighting control",
    ),
    TopicRule(
        "civilian_harm",
        ("OHCHR", "AOAV"),
        ("civilian", "casualties", "killed", "human rights"),
        "civilian casualties OHCHR",
    ),
    TopicRule(
        "people_reached",
        (),
        (
            "people reached",
            "response dashboard",
            "response overview",
            "humanitarian response",
            "response monitoring",
            "response update",
        ),
        "humanitarian response plan people reached",
    ),
)

LATEST_RULE = TopicRule("last_72_hours", (), (), "latest news humanitarian")


@lru_cache(maxsize=32)
def _title_pattern(rule: TopicRule) -> re.Pattern[str] | None:
    if not rule.title_terms:
        return None
    alternatives = "|".join(re.escape(term) for term in rule.title_terms)
    return re.compile(r"\b(?:" + alternatives + r")", re.IGNORECASE)


def _matches(rule: TopicRule, title: str, source: str) -> bool:
    if rule.publishers and source.casefold() in {p.casefold() for p in rule.publishers}:
        return True
    pattern = _title_pattern(rule)
    return pattern is not None and pattern.search(title) is not None


def _day(raw: Any) -> dt.date | None:
    """First 10 characters of a corpus date as a date; None when empty or malformed."""
    try:
        return dt.date.fromisoformat(str(raw or "")[:10])
    except ValueError:
        return None


class Report(NamedTuple):
    title: str
    source: str
    day: dt.date | None
    countries: tuple[str, ...]
    themes: tuple[str, ...]


def _str_tuple(raw: Any) -> tuple[str, ...]:
    """A JSON list column as strings; () when empty, malformed or not a list."""
    try:
        values = json.loads(raw) if raw else []
    except (ValueError, TypeError):
        return ()
    if not isinstance(values, list):
        return ()
    return tuple(value for value in values if isinstance(value, str))


_UNSET: Any = object()


def load_reports(countries: list[str], conn: sqlite3.Connection | None) -> list[Report] | None:
    """Every report of the country, newest first.

    Returns None when the corpus cannot be read. Closes only the connection it opened.
    """
    own = conn is None
    try:
        if own:
            conn = corpus.connect(readonly=True)
        if countries:
            clause, params = corpus._country_clause(countries)
            where = "WHERE 1=1" + clause
        else:
            # No country means no reports, never every report.
            where, params = "WHERE 0", []
        rows = conn.execute(
            f"SELECT r.title, r.source, r.date, r.countries, r.themes FROM reports r {where} ORDER BY r.date DESC",
            params,
        ).fetchall()
        return [
            Report(row[0] or "", row[1] or "", _day(row[2]), _str_tuple(row[3]), _str_tuple(row[4])) for row in rows
        ]
    except sqlite3.Error:
        return None
    finally:
        if own and conn is not None:
            conn.close()


def _suggest(label: str, query: str, today: dt.date) -> str:
    return " ".join(f"{label} {query} {MONTHS[today.month - 1]} {today.year}".split())


def _gap(
    topic: str,
    reason: str,
    matching: int | None,
    newest: dt.date | None,
    label: str,
    query: str,
    today: dt.date,
) -> dict[str, Any]:
    return {
        "topic": topic,
        "reason": reason,
        "matching_reports": matching,
        "newest_date": newest.isoformat() if newest else None,
        "suggested_queries": [_suggest(label, query, today)],
    }


def coverage_gaps(
    countries: list[str],
    *,
    country_name: str,
    now: dt.date | dt.datetime,
    empty_sections: tuple[str, ...] | list[str] = (),
    conn: sqlite3.Connection | None = None,
    reports: list[Report] | None | Any = _UNSET,
) -> list[dict[str, Any]]:
    """Topics the local corpus covers poorly for one country.

    `countries` are names or ISO codes (see corpus._country_clause); `country_name`
    is the display name, or "" when it could not be resolved. Pass `reports` from
    load_reports to skip the read; None means the corpus was unreadable. Never raises
    for a missing or unreadable corpus: every topic then reports `corpus_unavailable`.
    """
    today = now.date() if isinstance(now, dt.datetime) else now
    label = country_name or (countries[0] if countries else "")
    rules = (*TOPICS, LATEST_RULE)
    gaps: list[dict[str, Any]] = []

    if reports is _UNSET:
        reports = load_reports(list(countries), conn)
    if reports is None or (not reports and not country_name):
        reason = "corpus_unavailable" if reports is None else "country_name_unresolved"
        for rule in rules:
            gaps.append(_gap(rule.key, reason, None if reports is None else 0, None, label, rule.query, today))
    else:
        for rule in TOPICS:
            matching = [r for r in reports if _matches(rule, r.title, r.source)]
            if not matching:
                gaps.append(_gap(rule.key, "no_indexed_source", 0, None, label, rule.query, today))
                continue
            dated = [r.day for r in matching if r.day is not None]
            newest = max(dated) if dated else None
            if newest is not None and (today - newest).days > STALE_DAYS:
                gaps.append(_gap(rule.key, "stale", len(matching), newest, label, rule.query, today))
                continue
            recent = sum(1 for day in dated if (today - day).days <= STALE_DAYS)
            if recent < THIN_REPORTS:
                gaps.append(_gap(rule.key, "thin_coverage", len(matching), newest, label, rule.query, today))

        dated_all = [r.day for r in reports if r.day is not None]
        newest_any = max(dated_all) if dated_all else None
        if not reports:
            gaps.append(_gap(LATEST_RULE.key, "no_indexed_source", 0, None, label, LATEST_RULE.query, today))
        else:
            fresh = sum(1 for day in dated_all if (today - day).days <= FRESH_DAYS)
            if fresh < FRESH_REPORTS:
                gaps.append(_gap(LATEST_RULE.key, "thin_coverage", fresh, newest_any, label, LATEST_RULE.query, today))

    for section in empty_sections:
        gaps.append(_gap(section, "no_matching_passages", 0, None, label, section, today))
    return gaps


def build_slot(gaps: list[dict[str, Any]]) -> dict[str, Any]:
    """The SITREP section for outside context. Always required, even with no gaps."""
    return {
        "required": True,
        "title": SECTION_TITLE,
        "notice": SECTION_NOTICE,
        "status": "not_searched",
        "allowed_statuses": list(STATUSES),
        "status_line": STATUS_LINE,
        "item_format": ITEM_FORMAT,
        "topics": list(dict.fromkeys(gap["topic"] for gap in gaps)),
        "items": [],
    }
