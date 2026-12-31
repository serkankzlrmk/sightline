"""
sightline_read.verify — textual check that a cited passage contains a claim's figures.

Backs the `verify_claims` MCP tool. Deterministic, no model: each number in a
claim is looked up as text in the cited passage (and in the neighbouring
passages of the same source type, or in every passage of a cited report) with
tolerance for separators, scale words, percent forms and rounding. Read-only.

It does not check meaning. A figure can be present and still belong to another
row, population, place, date or unit; the excerpts exist so a reader can judge.
"""

from __future__ import annotations

import heapq
import ipaddress
import logging
import re
import sqlite3
import unicodedata
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import NamedTuple
from urllib.parse import urlsplit

from sightline_read import claim_context, corpus, tables
from sightline_read.corpus import strip_chunk_header
from sightline_read.response import clean_url, sanitize_passage, sanitize_text

MAX_CLAIMS = 30
MAX_CLAIM_CHARS = 1_000
MAX_NUMBERS_PER_CLAIM = 12
MAX_URL_CHARS = 500
MAX_LABEL_CHARS = 300
MAX_REPORT_CHUNKS = 200
MAX_SCAN_CHUNKS_PER_CALL = 1_000
MAX_IGNORED_SHOWN = 12
MAX_PAGE = 10_000
MAX_PAGE_SPAN = 100
MAX_OCCURRENCES_PER_PASSAGE = 4
MAX_CONTEXT_TRIES = 6
MAX_CELLS_PER_FIGURE = 100
EXCERPT_CHARS = 200
METHOD_NOTE = (
    "Checks textual presence only: each figure is looked up as text in the cited passage "
    "(and the passages either side of it), tolerating thousand separators, decimal commas, "
    "million/M/k scale words, percent forms and rounding of the claim. It does not check "
    "meaning: a found number may belong to a different row, population, place, date or unit. "
    "Read every excerpt before relying on a 'supported' result. Years and dates in a claim "
    "are not checked. Ranges, signs and label numbers (phase, version, codes such as COVID-19) "
    "are read as plain numbers. A figure written with more precision than an equal source value "
    "(1,200,000 vs 1.2 million) still counts as exact. Bare whole numbers from 1900 to 2100 are "
    "treated as years and not checked. A cited page (page or pages) is compared with the 1-based PDF "
    "page of each matching passage (page_match); a mismatch is a warning, not a status, because printed "
    "page labels can differ from PDF page numbers. Each found figure is also compared with the words around "
    "it in the source (same table cell, column header or sentence): context is consistent, weak, conflicting "
    "(the source names a different group, sex, quarter or year next to the figure) or unverified (claim "
    "language not comparable). This is a lexical check with a curated list of qualifiers; flattened tables "
    "can still mislead it. With table_id the figure is looked up in the cells of that stored table and its row "
    "and column are compared with the ones the claim gives (row, column) or names in its text."
)
PAGE_MISMATCH_WARNING = (
    "every found figure sits on a passage from a page other than the cited one; "
    "check the page number before relying on it"
)
STATUSES = (
    "supported",
    "context_conflict",
    "partially_supported",
    "incomplete",
    "not_found_in_source",
    "citation_not_found",
    "outside_corpus",
    "no_numbers",
    "invalid",
)
_BUDGET_REASON = "scan budget exhausted; cite the chunk_id instead"
_CAP_REASON = "report has more chunks than one scan covers; cite the chunk_id instead"
_CONTEXT_RANK = {"consistent": 3, "weak": 2, "unverified": 2, "conflicting": 0}
_URL_NOT_HELD = "url does not match a report in the corpus; cite the url or chunk_id returned by search_evidence"
_OUTSIDE_REASON = "outside Sightline, so not checked; neither supported nor false"
_SOURCE_HELD_REASON = (
    "a Sightline data source, not a report; compare with get_funding_and_displacement or list_indicators; "
    "not evidence that the figure is wrong"
)
_UNKNOWN_SOURCE_REASON = "could not tell whether Sightline holds this source"
# Full stops that a browser reads as "." in a host name.
_DOTS = str.maketrans("\u3002\uff0e\uff61", "...")
_PRIVATE_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home.arpa")

_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_IGNORED_SPANS = (
    re.compile(r"\[\d+\]"),
    re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b"),
    re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b"),
)
_PAGE_REF = re.compile(r"\(?\b(?:pp?\.|pages?|sayfa)\s?(\d{1,5})(?:\s?[-–]\s?(\d{1,5}))?\)?", re.IGNORECASE | re.ASCII)
_PAGES_FIELD = re.compile(r"^\s*(?:pp?\.?\s*)?(\d{1,5})(?:\s*[-–]\s*(\d{1,5}))?\s*$", re.IGNORECASE | re.ASCII)
_PAGE_DIGITS = re.compile(r"\d{1,5}", re.ASCII)
_PAGE_FIELD_ERROR = "page must be a positive integer"
_PAGES_FIELD_ERROR = 'pages must look like "12" or "12-13"'
_PAGES_BOTH_ERROR = "use page or pages, not both"
_NUMBER = re.compile(
    r"(?P<pre>%\s?|yüzde\s)?"
    r"(?<![\w.,])"
    r"(?:"
    r"(?P<gint>\d{1,3}(?P<sep>[,.'\u00a0\u202f])\d{3}(?:(?P=sep)\d{3})*)(?P<gdec>(?!(?P=sep))[.,]\d+)?"
    r"|(?P<pint>\d+)(?P<pdec>[.,]\d+)?"
    r")"
    r"(?:"
    r"(?P<scale>\s?(?:million|millions|mn|milyon|billion|billions|bn|milyar|thousand|thousands|bin)|[mMbBkK])"
    r"|(?P<psuf>\s?%|\s?per\s?cent|\s?pct)"
    r")?"
    r"(?!\w)",
    re.IGNORECASE,
)
_SCALE_WORDS = {
    "million": 1e6,
    "millions": 1e6,
    "mn": 1e6,
    "milyon": 1e6,
    "billion": 1e9,
    "billions": 1e9,
    "bn": 1e9,
    "milyar": 1e9,
    "thousand": 1e3,
    "thousands": 1e3,
    "bin": 1e3,
}
_SCALE_LETTERS = {"m": 1e6, "b": 1e9, "k": 1e3}
_YEAR_MIN, _YEAR_MAX = 1900, 2100
_RANK = {"exact": 3, "rounded": 2, "unit_in_context": 1}
_UNIT_WORDS = {1e6: ("million",), 1e9: ("billion",), 1e3: ("thousand",)}
_PERCENT_WORDS = ("%", "percent", "per cent")
_DIGITS = re.compile(r"[0-9]{1,18}")
_MAX_ID = 2**63
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class NumberMention:
    raw: str
    values: tuple[float, ...]
    mantissa: float
    decimals: int
    scale: float
    percent: bool
    start: int
    end: int


def _blank(pattern: re.Pattern, text: str, ignored: list[str]) -> str:
    def repl(match: re.Match) -> str:
        ignored.append(match.group(0))
        return " " * len(match.group(0))

    return pattern.sub(repl, text)


def _grouped_readings(match: re.Match) -> tuple[tuple[float, ...], int]:
    """Candidate values (primary reading first) and decimals for a thousands-grouped number."""
    gint, sep, gdec = match.group("gint"), match.group("sep"), match.group("gdec") or ""
    digits = gint.replace(sep, "")
    if gdec:
        frac = gdec[1:]
        return (float(f"{digits}.{frac}"),), len(frac)
    groups = gint.split(sep)
    if len(groups) > 2:
        return (float(digits),), 0
    first, last = groups
    if sep == ",":
        return (float(digits), float(f"{first}.{last}")), 0
    if sep == ".":
        return (float(f"{first}.{last}"), float(digits)), len(last)
    # Space-like separators (NBSP, narrow NBSP, apostrophe) are never decimals.
    return (float(digits),), 0


def _is_year(match: re.Match) -> bool:
    return (
        match.group("gint") is None
        and match.group("pdec") is None
        and match.group("scale") is None
        and match.group("psuf") is None
        and not match.group("pre")
        and _YEAR_MIN <= int(match.group("pint")) <= _YEAR_MAX
    )


def _mention(match: re.Match) -> NumberMention:
    scale_text = (match.group("scale") or "").strip().lower()
    scale = _SCALE_WORDS.get(scale_text) or _SCALE_LETTERS.get(scale_text, 1.0)
    if match.group("gint") is not None:
        candidates, decimals = _grouped_readings(match)
    else:
        pint, pdec = match.group("pint"), match.group("pdec")
        if pdec:
            candidates, decimals = (float(f"{pint}.{pdec[1:]}"),), len(pdec) - 1
        else:
            candidates, decimals = (float(pint),), 0
    return NumberMention(
        raw=match.group(0),
        values=tuple(c * scale for c in candidates),
        mantissa=candidates[0],
        decimals=decimals,
        scale=scale,
        percent=bool(match.group("pre") or match.group("psuf")),
        start=match.start(),
        end=match.end(),
    )


def extract_numbers(text: str) -> tuple[list[NumberMention], list[str]]:
    """Figures in a text, in order, plus the raw dates, [n] markers and bare years skipped.

    URLs are masked so numbers inside them are never read. Plain spaces are not
    thousand separators, so "740 000" is two numbers; NBSP and narrow NBSP are.
    """
    ignored: list[str] = []
    masked = _URL.sub(lambda match: " " * len(match.group(0)), str(text or ""))
    for pattern in _IGNORED_SPANS:
        masked = _blank(pattern, masked, ignored)
    mentions: list[NumberMention] = []
    for match in _NUMBER.finditer(masked):
        if _is_year(match):
            ignored.append(match.group(0))
            continue
        mentions.append(_mention(match))
    return mentions, ignored


def _eq(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-9 * max(1.0, abs(a))


def match_kind(claim: NumberMention, found: NumberMention, passage_text: str) -> str | None:
    """How a figure from the claim appears in a passage: exact, rounded, unit_in_context or None.

    The claim is read through its primary reading only; the passage keeps every reading.
    """
    if found.percent == claim.percent and any(_eq(claim.values[0], f) for f in found.values):
        return "exact"
    if (claim.percent or claim.scale > 1) and found.percent == claim.percent and claim.mantissa != 0:
        # Rounding goes one way only: the source must be finer than the claim, never coarser.
        claim_step = 10**-claim.decimals * claim.scale
        found_step = 10**-found.decimals * found.scale
        tolerance = 0.5 * 10**-claim.decimals + 1e-9
        if found_step < claim_step and any(abs(f / claim.scale - claim.mantissa) <= tolerance for f in found.values):
            return "rounded"
    if (claim.percent or claim.scale > 1) and not found.percent and found.scale == 1:
        if any(_eq(f, claim.mantissa) for f in found.values):
            lowered = passage_text.lower()
            units = _PERCENT_WORDS if claim.percent else _UNIT_WORDS.get(claim.scale, ())
            if any(unit in lowered for unit in units):
                return "unit_in_context"
    return None


def normalise_url(url: str) -> list[str]:
    """Spellings of a URL that may be stored in the corpus (scheme, www. and trailing slash vary)."""
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return []
    if not host:
        return []
    bare = host[4:] if host.startswith("www.") else host
    path = parts.path.rstrip("/")
    variants: list[str] = []
    for scheme in ("https", "http"):
        for name in (bare, f"www.{bare}"):
            for trail in ("/", ""):
                candidate = f"{scheme}://{name}{path}{trail}"
                if candidate not in variants:
                    variants.append(candidate)
    return variants


def reliefweb_node_id(url: str) -> int | None:
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if host not in ("reliefweb.int", "www.reliefweb.int"):
        return None
    match = re.fullmatch(r"/node/(\d+)/?", parts.path)
    return int(match.group(1)) if match else None


def _is_reliefweb(url: str) -> bool:
    try:
        host = (urlsplit(str(url or "").strip()).hostname or "").lower()
    except ValueError:
        return False
    return host in ("reliefweb.int", "www.reliefweb.int")


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def web_url_problem(url: str) -> str | None:
    """Why a URL cannot be a public web address, or None when it can. Reads the text only, no network call."""
    if len(url) > MAX_URL_CHARS:
        return f"url is longer than {MAX_URL_CHARS} characters"
    if any(ch.isspace() or ch == "\\" or unicodedata.category(ch).startswith("C") for ch in url):
        return "url contains a space, control character or backslash"
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "url is malformed or has an invalid port"
    if port == 0:
        return "url is malformed or has an invalid port"
    if parts.scheme not in ("http", "https"):
        return "url must start with http:// or https://"
    if "@" in parts.netloc:
        return "url must not contain a user name or password"
    if not host:
        return "url has no host name"
    host = host.translate(_DOTS)
    if "[" in parts.netloc or _is_ip_address(host.rstrip(".")):
        return "url must use a host name, not an IP address"
    name = host.rstrip(".")
    if name == "localhost" or name.endswith(_PRIVATE_HOST_SUFFIXES):
        return "url must not point to a private or local host name"
    if "." not in name:
        return "url host name must contain a dot"
    last = name.rsplit(".", 1)[-1]
    if last.isdigit() or last.startswith("0x"):
        return "url host name must not end in a number"
    return None


def _outside_verdict(url: str, is_outside: Callable[[str], bool | None]) -> tuple[str, str]:
    """(status, reason) for a URL that matches no report, when the checker of outside sources is given."""
    problem = web_url_problem(url)
    if problem is not None:
        return "citation_not_found", problem
    verdict = is_outside(url)
    if verdict is True:
        return "outside_corpus", _OUTSIDE_REASON
    if verdict is False:
        return "citation_not_found", _SOURCE_HELD_REASON
    if _is_reliefweb(url):
        return "citation_not_found", _URL_NOT_HELD
    return "citation_not_found", _UNKNOWN_SOURCE_REASON


def url_in_corpus(url: str) -> bool | None:
    """True when a report in the corpus has this URL, False when none does, None when that is unknown.

    None when the corpus is unavailable, and for a reliefweb.int URL that matches no
    report: reports age out of the corpus and /report/... spellings are not resolved.
    """
    node_id = reliefweb_node_id(url)
    try:
        conn = corpus.connect(readonly=True)
    except sqlite3.OperationalError:
        return None
    try:
        if node_id is not None:
            report = _report_by_id(conn, node_id, {})
        else:
            variants = normalise_url(url)
            report = _report_by_urls(conn, variants, {}) if variants else None
    except sqlite3.Error:
        return None
    finally:
        conn.close()
    if report is not None:
        return True
    return None if _is_reliefweb(url) else False


# ── Citation resolution ─────────────────────────────────────────────────────


def _as_id(value) -> int | None:
    """A positive id that SQLite can bind (below 2**63), from an int or a digit string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and _DIGITS.fullmatch(value.strip()):
        value = int(value.strip())
    if isinstance(value, int) and 0 < value < _MAX_ID:
        return value
    return None


def _valid_span(span: tuple[int, int]) -> bool:
    start, end = span
    return 1 <= start <= end <= MAX_PAGE and end - start + 1 <= MAX_PAGE_SPAN


def _page_number(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str) and _PAGE_DIGITS.fullmatch(value.strip()):
        value = int(value.strip())
    if isinstance(value, int) and 1 <= value <= MAX_PAGE:
        return value
    return None


def _page_span(value) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    match = _PAGES_FIELD.match(value)
    if match is None:
        return None
    span = (int(match.group(1)), int(match.group(2) or match.group(1)))
    return span if _valid_span(span) else None


def _parse_pages(raw: dict) -> tuple[tuple[int, int] | None, str | None]:
    """The cited (start, end) pages from the claim's page or pages field, or a reason it is invalid."""
    page, pages = raw.get("page"), raw.get("pages")
    if page is not None and pages is not None:
        return None, _PAGES_BOTH_ERROR
    if page is not None:
        number = _page_number(page)
        return ((number, number), None) if number is not None else (None, _PAGE_FIELD_ERROR)
    if pages is not None:
        span = _page_span(pages)
        return (span, None) if span is not None else (None, _PAGES_FIELD_ERROR)
    return None, None


def _text_page_refs(text: str) -> tuple[str, list[str], list[tuple[int, int]]]:
    """The text with page references blanked (length kept), the references as written, and their pages."""
    refs: list[str] = []
    pages: list[tuple[int, int]] = []

    def repl(match: re.Match) -> str:
        refs.append(match.group(0))
        start = int(match.group(1))
        pages.append((start, int(match.group(2) or match.group(1))))
        return " " * len(match.group(0))

    return _PAGE_REF.sub(repl, text), refs, pages


def _parse_claim(raw) -> tuple[dict | None, str | None]:
    if not isinstance(raw, dict):
        return None, "claim must be an object with text and a table_id, chunk_id, url or report_id"
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        return None, "text is required"
    if len(text) > MAX_CLAIM_CHARS:
        return None, f"text is longer than {MAX_CLAIM_CHARS} characters"
    ids: dict[str, int | None] = {}
    for key in ("table_id", "chunk_id", "report_id"):
        value = raw.get(key)
        if value is None:
            ids[key] = None
            continue
        number = _as_id(value)
        if number is None:
            return None, f"{key} must be a positive integer"
        ids[key] = number
    url = raw.get("url")
    if url is not None and not isinstance(url, str):
        return None, "url must be a string"
    if isinstance(url, str) and len(url) > MAX_URL_CHARS:
        return None, "url is too long"
    labels: dict[str, str | None] = {}
    for key in ("row", "column"):
        label = raw.get(key)
        if label is not None and (not isinstance(label, str) or not label.strip() or len(label) > MAX_LABEL_CHARS):
            return None, f"{key} must be the text of a {key} label (at most {MAX_LABEL_CHARS} characters)"
        if label is not None and ids["table_id"] is None:
            return None, f"{key} needs a table_id from get_report_tables"
        labels[key] = label
    pages, problem = _parse_pages(raw)
    if problem:
        return None, problem
    return {
        "text": text,
        "table_id": ids["table_id"],
        "row": labels["row"],
        "column": labels["column"],
        "chunk_id": ids["chunk_id"],
        "report_id": ids["report_id"],
        "url": (url or "").strip() or None,
        "pages": pages,
    }, None


def _chunk_row(conn: sqlite3.Connection, chunk_id: int, cache: dict) -> dict | None:
    key = ("chunk", chunk_id)
    if key not in cache:
        row = conn.execute(
            "SELECT c.id AS chunk_id, c.report_id, c.chunk_index, c.source_type, c.content, "
            f"{corpus.page_columns_sql(conn, 'c')}, "
            "r.url, r.title, r.date FROM chunks c JOIN reports r ON r.report_id = c.report_id "
            "WHERE c.id = ? AND r.url LIKE 'http%'",
            (chunk_id,),
        ).fetchone()
        cache[key] = dict(row) if row else None
    return cache[key]


def _report_by_id(conn: sqlite3.Connection, report_id: int, cache: dict) -> dict | None:
    key = ("report", report_id)
    if key not in cache:
        row = conn.execute(
            "SELECT report_id, url, title, date FROM reports WHERE report_id = ? AND url LIKE 'http%'",
            (report_id,),
        ).fetchone()
        cache[key] = dict(row) if row else None
    return cache[key]


def _report_by_urls(conn: sqlite3.Connection, variants: list[str], cache: dict) -> dict | None:
    key = ("urls", tuple(variants))
    if key not in cache:
        placeholders = ",".join("?" for _ in variants)
        row = conn.execute(
            "SELECT report_id, url, title, date FROM reports "
            f"WHERE url LIKE 'http%' AND url IN ({placeholders}) ORDER BY date DESC LIMIT 1",
            variants,
        ).fetchone()
        cache[key] = dict(row) if row else None
    return cache[key]


def _report_chunks(conn: sqlite3.Connection, report_id: int, cache: dict) -> list[dict]:
    key = ("chunks", report_id)
    if key not in cache:
        rows = conn.execute(
            "SELECT id AS chunk_id, chunk_index, source_type, content, "
            f"{corpus.page_columns_sql(conn)} FROM chunks "
            "WHERE report_id = ? ORDER BY chunk_index LIMIT ?",
            (report_id, MAX_REPORT_CHUNKS + 1),
        ).fetchall()
        cache[key] = [dict(row) for row in rows]
    return cache[key]


def _citation(resolved_by: str, report: dict, *, chunk_id: int | None = None, truncated: bool = False) -> dict:
    citation = {
        "resolved_by": resolved_by,
        "report_id": report["report_id"],
        "url": clean_url(report["url"]),
        "title": sanitize_text(report["title"])[:200],
        "published_at": (report["date"] or "")[:10],
    }
    if chunk_id is not None:
        citation["chunk_id"] = chunk_id
    if truncated:
        citation["scan_truncated"] = True
        citation["scan_reason"] = _CAP_REASON
    return citation


def _resolve_citation(conn: sqlite3.Connection, claim: dict, cache: dict) -> tuple[dict | None, list[dict], str]:
    """(citation, candidate passages, failure reason). Chunk id beats url beats report id."""
    chunk_id, report_id, url = claim["chunk_id"], claim["report_id"], claim["url"]
    if chunk_id is None and report_id is None and url is None:
        return None, [], "no citation given (table_id, chunk_id, url or report_id)"

    if chunk_id is not None:
        row = _chunk_row(conn, chunk_id, cache)
        if row is None:
            return None, [], "chunk_id not found in the corpus"
        if report_id is not None and report_id != row["report_id"]:
            return None, [], "chunk_id does not belong to report_id"
        neighbours = conn.execute(
            "SELECT id AS chunk_id, chunk_index, source_type, content, "
            f"{corpus.page_columns_sql(conn)} FROM chunks "
            "WHERE report_id = ? AND chunk_index IN (?, ?) AND source_type = ?",
            (row["report_id"], row["chunk_index"] - 1, row["chunk_index"] + 1, row["source_type"]),
        ).fetchall()
        candidates = sorted(
            [row, *(dict(n) for n in neighbours)],
            key=lambda candidate: candidate["chunk_index"],
        )
        citation = _citation("chunk_id", row, chunk_id=row["chunk_id"])
        citation["page_start"] = row["page_start"]
        citation["page_end"] = row["page_end"]
        return citation, candidates, ""

    if url is not None:
        node_id = reliefweb_node_id(url)
        if node_id is not None:
            report = _report_by_id(conn, node_id, cache)
        else:
            variants = normalise_url(url)
            report = _report_by_urls(conn, variants, cache) if variants else None
        if report is None:
            return (
                None,
                [],
                _URL_NOT_HELD,
            )
        resolved_by = "url"
    else:
        report = _report_by_id(conn, report_id, cache)
        if report is None:
            return None, [], "report_id not found in the corpus"
        resolved_by = "report_id"

    rows = _report_chunks(conn, report["report_id"], cache)
    truncated = len(rows) > MAX_REPORT_CHUNKS
    return _citation(resolved_by, report, truncated=truncated), rows[:MAX_REPORT_CHUNKS], ""


def _resolve(conn: sqlite3.Connection | None, claim: dict, cache: dict) -> tuple[dict | None, list[dict], str]:
    if conn is None:
        return None, [], "corpus unavailable"
    try:
        return _resolve_citation(conn, claim, cache)
    except sqlite3.OperationalError:
        return None, [], "corpus unavailable"


# ── Matching and excerpts ───────────────────────────────────────────────────


# "915 377" grouped with plain spaces. In flattened table text two cells look the same.
_SPACED_IN_TEXT = re.compile(r"(?<![\w.,:/+-])(?<!\d )\d{1,3}(?: \d{3}){1,3}(?!\w)(?! ?\d)")
# It is read as one number only inside a sentence, between these, or alone in a "|" cell.
_PROSE_BEFORE = re.compile(
    r"(?:(?<![\w-])(?P<word>[^\W\d_]{2,20})(?P<colon>:?)|:|(?<!\w)(?:USD|EUR|US\$|[$€£]))[ ]\(?$|(?:US\$|[$€£])$"
)
_PROSE_AFTER = re.compile(r"[ ](?:[^\W\d_]{2,}|USD|EUR|[$€£])|[ ]?%|[ ]?\)|[.,;](?:\s|$)|[.,]\d{1,2}[ ][^\W\d_]{2,}")
_OPENING_WORDS = frozenset(
    "about almost approximately around environ estimated nearly over près some total yaklaşık".split()
)
# After these the first group is a number of its own: "phase 3 500 people", "under 5 300 children", "12 mars 300".
_OWN_NUMBER_WORDS = frozenset(
    "age aged ages annex area below block camp category chapter class cluster day days district figure five grade group level "
    "moins no note number objective page part phase phases priority round section sector sheet site stage step table tier "
    "type under unit update ward week year zone "
    "janvier février mars avril mai juin juillet août septembre octobre novembre décembre "
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split()
)
# "aged 5 to 17 300 children", "tables 2 and 3 150 people"
_LIST_WORDS = frozenset("and et or ou to y ve à".split())


def _is_one_number(text: str, start: int, end: int) -> bool:
    """Whether a run of space-separated digit groups can only be one figure of a sentence or one table cell."""
    before = text[max(0, start - 24) : start]
    after = text[end : end + 24]
    line_before = before.rsplit("\n", 1)[-1].rstrip(" ")
    line_after = after.split("\n", 1)[0].lstrip(" ")
    if line_before.endswith("|") and (not line_after or line_after.startswith("|")):
        return True
    if line_after.startswith("|") and not line_before and len(before) < 24:
        return True
    lead = _PROSE_BEFORE.search(before)
    tail = _PROSE_AFTER.match(after)
    if lead is None or tail is None:
        return False
    follows = tail.group(0).strip()
    if follows[:1].isupper() and follows not in ("USD", "EUR", "IDPs"):
        return False
    word = lead.group("word")
    if word is None:
        return True
    lowered = word.lower()
    if not word.islower() and not lead.group("colon") and lowered not in _OPENING_WORDS:
        return False
    if lowered in _LIST_WORDS and text.find(" ", start) - start < 3:
        return False
    return lowered not in _OWN_NUMBER_WORDS


def _spaced_mentions(text: str) -> list[NumberMention]:
    """The one-number reading of figures a passage groups with plain spaces: "915 377" as 915,377.

    Added to the separate readings 915 and 377, never instead of them. The start is that of the first group.
    """
    if _SPACED_IN_TEXT.search(text) is None:
        return []
    found = []
    masked = _context_mask(text)
    for match in _SPACED_IN_TEXT.finditer(masked):
        if not _is_one_number(masked, match.start(), match.end()):
            continue
        # The tail holds a unit such as "%" or "million".
        joined = match.group(0).replace(" ", "\u202f") + masked[match.end() : match.end() + 12]
        number = _NUMBER.match(joined)
        if number is not None and number.end() >= len(match.group(0)):
            mention = _mention(number)
            found.append(replace(mention, start=match.start(), end=match.start() + mention.end))
    return found


def _prepare(candidate: dict, cache: dict) -> dict:
    """Passage text as shown to the reader (header removed, markup neutralised) and its figures.

    Every reading of every figure is indexed by value, so a claim figure is
    looked up with a binary search instead of compared with each figure.
    A parse that misses the cache is charged to the call's scan budget.
    """
    key = ("parsed", candidate["chunk_id"])
    if key not in cache:
        cache["scan_budget"] -= 1
        text = sanitize_passage(strip_chunk_header(str(candidate["content"] or "")))
        mentions, _ = extract_numbers(text)
        spaced = _spaced_mentions(text)
        readings = sorted(
            ((value, mention) for mention in [*mentions, *spaced] for value in mention.values), key=lambda p: p[0]
        )
        figure_spans = [(mention.start, mention.end) for mention in mentions]
        cache[key] = {
            "chunk_id": candidate["chunk_id"],
            "chunk_index": candidate["chunk_index"],
            "page_start": candidate["page_start"],
            "page_end": candidate["page_end"],
            "text": text,
            "mentions": mentions,
            "index_by_start": {mention.start: index for index, mention in enumerate(mentions)},
            "figure_spans": figure_spans,
            "context": None,
            "spaced": {(mention.start, mention.end) for mention in spaced},
            "spaced_context": None,
            "values": [value for value, _ in readings],
            "by_value": [mention for _, mention in readings],
        }
    return cache[key]


def _passage_context(passage: dict) -> claim_context.PassageText:
    """The passage prepared for the context check; built on first use, since most passages are never compared."""
    if passage["context"] is None:
        passage["context"] = claim_context.passage_text(_context_mask(passage["text"]), passage["figure_spans"])
    return passage["context"]


def _spaced_context(passage: dict) -> tuple[claim_context.PassageText, dict[int, int]]:
    """The passage for the context check with each spaced figure as one figure, and the index of each by start."""
    if passage["spaced_context"] is None:
        joined = sorted(passage["spaced"])
        starts = [start for start, _ in joined]
        spans = list(joined)
        for start, end in passage["figure_spans"]:
            before = bisect_right(starts, start) - 1
            if before < 0 or start >= joined[before][1]:
                spans.append((start, end))
        spans.sort()
        text = claim_context.passage_text(_context_mask(passage["text"]), spans)
        passage["spaced_context"] = (text, {start: index for index, (start, _) in enumerate(spans)})
    return passage["spaced_context"]


def _context_mask(text: str) -> str:
    """The text with URLs and dates blanked (length kept), so their digits are never read as years or words."""
    masked = _URL.sub(lambda match: " " * len(match.group(0)), text)
    for pattern in _IGNORED_SPANS:
        masked = pattern.sub(lambda match: " " * len(match.group(0)), masked)
    return masked


def _context_for(option: _Option, side: claim_context.ClaimSide, cache: dict) -> claim_context.ContextResult:
    """The context result of one candidate figure against one claim figure. The passage side is cached."""
    passage = option.passage
    span = (option.found.start, option.found.end)
    key = ("ctx", passage["chunk_id"], *span)
    if key not in cache:
        if span in passage["spaced"]:
            context, index_by_start = _spaced_context(passage)
        else:
            context, index_by_start = _passage_context(passage), passage["index_by_start"]
        cache[key] = claim_context.passage_side(context, index_by_start[option.found.start])
    return claim_context.compare(side, cache[key])


def _window(passage: dict, lo: float, hi: float) -> list[NumberMention]:
    """Figures of the passage with a reading between lo and hi."""
    start = bisect_left(passage["values"], lo)
    end = bisect_right(passage["values"], hi)
    return passage["by_value"][start:end]


def _page_match(passage: dict, cited: tuple[int, int] | None) -> bool | None:
    """Whether the passage's PDF pages overlap the cited pages; None when either is unknown."""
    if cited is None or passage["page_start"] is None:
        return None
    start = passage["page_start"]
    end = passage["page_end"] if passage["page_end"] is not None else start
    return start <= cited[1] and cited[0] <= end


def _page_rank(passage: dict, cited: tuple[int, int] | None) -> int:
    """0 on the cited pages (or without a cited page), 1 when the passage has no pages, 2 elsewhere."""
    match = _page_match(passage, cited)
    if match is None:
        return 0 if cited is None else 1
    return 0 if match else 2


def _hits_in_passage(claim: NumberMention, passage: dict) -> list[tuple[str, NumberMention]]:
    """Up to MAX_OCCURRENCES_PER_PASSAGE figures of the passage that match one claim figure, strongest first.

    Each passage figure is listed once with its strongest match kind. Only the
    figures inside the value windows where a match is possible are compared;
    match_kind still decides each candidate.
    """
    primary = claim.values[0]
    spans = [(primary, primary)]
    if claim.percent or claim.scale > 1:
        tolerance = 0.5 * 10**-claim.decimals + 1e-9
        spans.append(((claim.mantissa - tolerance) * claim.scale, (claim.mantissa + tolerance) * claim.scale))
        spans.append((claim.mantissa, claim.mantissa))
    best: dict[tuple[int, int], tuple[str, NumberMention]] = {}
    for lo, hi in spans:
        margin = 1e-6 * max(1.0, abs(hi))
        for found in _window(passage, lo - margin, hi + margin):
            kind = match_kind(claim, found, passage["text"])
            if kind is None:
                continue
            key = (found.start, found.end)
            if key not in best or _RANK[kind] > _RANK[best[key][0]]:
                best[key] = (kind, found)
    hits = sorted(best.values(), key=lambda hit: (-_RANK[hit[0]], hit[1].start))
    return hits[:MAX_OCCURRENCES_PER_PASSAGE]


class _Option(NamedTuple):
    """One passage figure that matches a claim figure, with its page rank (lower is better)."""

    page_rank: int
    passage: dict
    found: NumberMention
    kind: str


def _figure_options(
    claim_mentions: list[NumberMention],
    prepared: list[dict],
    cited_id: int | None,
    cited_pages: tuple[int, int] | None,
) -> list[list[_Option]]:
    """For each claim figure, its candidate passage figures in preference order (empty when none match).

    Passages are ranked by how many figures they match, then by whether they sit on
    the cited pages, then by the cited chunk, then by lowest chunk_index. Candidates
    for a figure are ordered by page (cited pages first, unknown pages next, other
    pages last), then the best passage before the others, the others by lowest
    chunk_index, then match kind and position.
    """
    hits_per_passage: list[dict[int, list[tuple[str, NumberMention]]]] = []
    for passage in prepared:
        hits: dict[int, list[tuple[str, NumberMention]]] = {}
        for k, claim in enumerate(claim_mentions):
            found_hits = _hits_in_passage(claim, passage)
            if found_hits:
                hits[k] = found_hits
        hits_per_passage.append(hits)

    options: list[list[_Option]] = [[] for _ in claim_mentions]
    if not any(hits_per_passage):
        return options

    def passage_key(i: int) -> tuple:
        passage = prepared[i]
        on_cited = cited_pages is not None and _page_match(passage, cited_pages) is True
        count = len(hits_per_passage[i])
        return (count, count if on_cited else 0, passage["chunk_id"] == cited_id, -passage["chunk_index"])

    best = max(range(len(prepared)), key=passage_key)
    for k in range(len(claim_mentions)):
        keyed: list[tuple[tuple, int, str, NumberMention]] = []
        for i, passage in enumerate(prepared):
            hits = hits_per_passage[i].get(k)
            if not hits:
                continue
            page_rank = _page_rank(passage, cited_pages)
            for kind, found in hits:
                keyed.append(
                    ((page_rank, i != best, passage["chunk_index"], -_RANK[kind], found.start), i, kind, found)
                )
        # choose() reads at most MAX_CONTEXT_TRIES options, so only those are built.
        top = heapq.nsmallest(MAX_CONTEXT_TRIES, keyed, key=lambda item: item[0])
        options[k] = [_Option(key[0], prepared[i], found, kind) for key, i, kind, found in top]
    return options


def _choose_all(options: list[list[_Option]], choose: Callable) -> list:
    """For each claim figure, (passage, found mention, kind, context) for the option choose() picks, or None."""
    result: list = []
    for k, figure_options in enumerate(options):
        if not figure_options:
            result.append(None)
            continue
        chosen, context = choose(k, figure_options)
        result.append((chosen.passage, chosen.found, chosen.kind, context))
    return result


def _match(
    claim_mentions: list[NumberMention],
    prepared: list[dict],
    cited_id: int | None,
    cited_pages: tuple[int, int] | None,
    choose: Callable[[int, list[_Option]], tuple[_Option, claim_context.ContextResult]],
) -> list:
    """For each claim figure, (passage, found mention, kind, context) or None. See _figure_options."""
    return _choose_all(_figure_options(claim_mentions, prepared, cited_id, cited_pages), choose)


def _figure_key(claim_mentions: list[NumberMention]) -> tuple:
    """The part of a claim that matching reads: values, precision, scale and percent (not its wording)."""
    return tuple((m.values, m.mantissa, m.decimals, m.scale, m.percent) for m in claim_mentions)


def _scan(
    claim_mentions: list[NumberMention],
    candidates: list[dict],
    citation: dict,
    cache: dict,
    cited_pages: tuple[int, int] | None,
    choose: Callable,
) -> tuple[list, bool]:
    """Match figures against the candidate passages; (hits, scan was cut short by the call budget).

    Chunk-mode citations scan at most three passages and are always served. Report-mode
    scans parse only chunks that are not yet cached while the per-call budget lasts; a
    chunk that would need a parse beyond the budget is skipped, but chunks already parsed
    are always matched. The expensive part, the candidate figures per claim figure, is
    cached per report, figure set and cited pages; only the cheap context choice runs
    for each claim.
    """
    if citation["resolved_by"] == "chunk_id":
        prepared = [_prepare(candidate, cache) for candidate in candidates]
        return _match(claim_mentions, prepared, citation["chunk_id"], cited_pages, choose), False

    key = ("options", citation["report_id"], _figure_key(claim_mentions), cited_pages)
    if key not in cache:
        ordered = candidates
        if cited_pages is not None:
            ordered = sorted(candidates, key=lambda candidate: _page_match(candidate, cited_pages) is not True)
        prepared_passages: list[dict] = []
        skipped = False
        for candidate in ordered:
            if ("parsed", candidate["chunk_id"]) not in cache and cache["scan_budget"] <= 0:
                skipped = True
                continue
            prepared_passages.append(_prepare(candidate, cache))
        cache[key] = (_figure_options(claim_mentions, prepared_passages, None, cited_pages), skipped)
    options, skipped = cache[key]
    return _choose_all(options, choose), skipped


def _excerpt(text: str, start: int, end: int) -> str:
    """Passage text around a figure, snapped to word boundaries and capped at EXCERPT_CHARS."""
    lo = max(0, start - 90)
    hi = min(len(text), end + 90)
    if lo > 0:
        cut = text.rfind(" ", max(0, lo - 15), lo)
        if cut != -1:
            lo = cut
    if hi < len(text):
        cut = text.find(" ", hi, min(len(text), hi + 15))
        if cut != -1:
            hi = cut
    prefix = "…" if lo > 0 else ""
    suffix = "…" if hi < len(text) else ""
    body = " ".join(text[lo:hi].split())
    room = EXCERPT_CHARS - len(prefix) - len(suffix)
    if len(body) > room:
        body = body[:room].rstrip()
        suffix = "…"
    return prefix + body + suffix


def _json_value(value: float) -> int | float:
    rounded = round(value, 6)
    return int(rounded) if float(rounded).is_integer() else rounded


def _base_number(mention: NumberMention) -> dict:
    return {"text": mention.raw, "value": _json_value(mention.values[0]), "percent": mention.percent}


def _echo(text: str) -> str:
    """The claim as shown back to the caller: markup and script schemes removed, one line, capped."""
    return " ".join(sanitize_passage(text).split())[:160]


def _context_fields(context: claim_context.ContextResult) -> dict:
    fields: dict = {
        "context": context.status,
        "context_basis": context.basis,
        "terms_found": list(context.terms_found),
        "terms_missing": list(context.terms_missing),
    }
    if context.reason:
        fields["context_reason"] = context.reason
    if context.conflicts:
        fields["qualifier_conflicts"] = [
            {"claim": claim_label, "source": source_label} for claim_label, source_label in context.conflicts
        ]
    return fields


def _finish(item: dict, numbers: list[dict], cited: tuple[int, int] | None, incomplete: bool) -> dict:
    """Set the claim's status and warnings from the result of each of its figures."""
    found_count = sum(1 for number in numbers if number["found"])
    conflicting = [number for number in numbers if number.get("context") == "conflicting"]
    if found_count == len(numbers):
        status = "context_conflict" if conflicting else "supported"
    elif incomplete:
        status = "incomplete"
    elif found_count:
        status = "partially_supported"
    else:
        status = "not_found_in_source"
    item.update(status=status, numbers=numbers)
    warnings: list[str] = []
    found_numbers = [number for number in numbers if number["found"]]
    if cited is not None and found_numbers and all(number["page_match"] is False for number in found_numbers):
        item["page_mismatch"] = True
        warnings.append(PAGE_MISMATCH_WARNING)
    if conflicting:
        item["context_conflicts"] = len(conflicting)
        for number in conflicting:
            for conflict in number.get("qualifier_conflicts", []):
                warnings.append(
                    f'figure "{number["text"]}" sits next to {conflict["source"]}, '
                    f"not {conflict['claim']}; check the row"
                )
    if warnings:
        item["warnings"] = warnings
    return item


# ── Claims that cite a stored table ─────────────────────────────────────────

_SPACED_THOUSANDS = re.compile(r"(?<![\d.,])\d{1,3}(?: \d{3})+(?![\d])")


_ROW_UNIT = re.compile(r"\(([^()]*)\)|,\s*([^,()]*)$")
# "(>20% GAM)" and "(per thousand people)" do not give the unit of the row's values.
_NOT_A_UNIT = re.compile(r"\d|\bper\b(?!\s+cent)", re.IGNORECASE)


class _CellFigure(NamedTuple):
    row: int
    column: int
    mention: NumberMention


def _cell_mentions(cell: str) -> list[NumberMention]:
    """Figures of a table cell. A bare 2014 is a value here, and "740 000" is one number."""
    joined = _SPACED_THOUSANDS.sub(lambda match: match.group(0).replace(" ", "\u202f"), cell)
    return [_cell_mention(match) for match in _NUMBER.finditer(joined)]


def _row_unit(label: str) -> str:
    """The unit a row label gives in brackets or after its last comma: "Growth (percent)", "Coverage, %"."""
    parts = [part for found in _ROW_UNIT.findall(label) for part in found if part]
    return " ".join(part for part in parts if not _NOT_A_UNIT.search(part))


def _cell_mention(match: re.Match) -> NumberMention:
    """A figure of a cell without the unlikely decimal reading: a plain "1,000" or "1.000" is never 1.

    "5.000%", "3,250 million" and "0,500" keep it, because decimals are likely there.
    """
    mention = _mention(match)
    if len(mention.values) < 2 or mention.percent or mention.scale != 1 or match.group("gint").startswith("0"):
        return mention
    whole = max(mention.values)
    if match.group("sep") == "," or match.group("gint").endswith("000"):
        return replace(mention, values=(whole,), mantissa=whole, decimals=0)
    return mention


def _cited_table(conn: sqlite3.Connection | None, claim: dict, cache: dict) -> tuple[dict | None, str]:
    if conn is None:
        return None, "corpus unavailable"
    key = ("table", claim["table_id"])
    if key not in cache:
        try:
            table = tables.table_by_id(conn, claim["table_id"])
        except sqlite3.OperationalError:
            return None, "no stored tables are available"
        if table is not None:
            table["figures"] = [
                _CellFigure(r, c, mention)
                for r, row in enumerate(table["rows"])
                for c, cell in enumerate(row[: len(table["header"])])
                if c
                for mention in _cell_mentions(cell)
            ]
            labels = [table["title"], *table["header"], *(row[0] for row in table["rows"])]
            table["label_figures"] = [mention for text in labels for mention in _cell_mentions(text)]
        cache[key] = table
    table = cache[key]
    if table is None:
        return None, "table_id not found; get the current ids from get_report_tables"
    if claim["report_id"] is not None and claim["report_id"] != table["report_id"]:
        return None, "table_id does not belong to report_id"
    return table, ""


def _cited_place(table: dict, claim: dict, text: str, mentions: list[NumberMention]) -> tuple[tables.Cited | None, str]:
    """The rows and columns the claim is about, or the reason a given label is not usable."""
    labels = [row[0] for row in table["rows"]]
    headers = table["header"]
    words = tables.claim_words(text)
    rows: set[int] = set()
    columns: set[int] = set()
    if claim["row"] is not None:
        rows = tables.find_label(labels, claim["row"])
        if not rows:
            close = "; ".join(tables.similar_labels(labels, claim["row"]))
            return None, f"row is not one label of this table; use a full row label, such as: {close}"
    if claim["column"] is not None:
        columns = {c for c in tables.find_label(headers, claim["column"]) if c}
        if not columns:
            close = "; ".join(tables.similar_labels(headers[1:], claim["column"]))
            return None, f"column is not one value column of this table; use a full column header, such as: {close}"
    values = sum(1 for mention in mentions if not _in_labels(table, mention))
    return tables.Cited(
        rows=tables.Axis(frozenset(rows), frozenset(tables.named_labels(labels, words))),
        columns=tables.Axis(frozenset(columns), frozenset(c for c in tables.named_labels(headers, words) if c)),
        single_figure=values <= 1,
        words=frozenset(words),
    ), ""


def _best_cell(table: dict, mention: NumberMention, side: claim_context.ClaimSide, place: tables.Cited) -> tuple | None:
    """(cell figure, match kind, context) of the cell that agrees best with the claim, or None.

    Cells in the cited rows and columns are looked at first, and at most MAX_CELLS_PER_FIGURE
    are compared: a table full of the same value would otherwise be slow to check.
    """
    matches: list[tuple[int, int, _CellFigure, str]] = []
    for figure in table["figures"]:
        # The unit can be in the column header, the row label ("Growth (percent)") or the title.
        units = f"{table['header'][figure.column]} {_row_unit(table['rows'][figure.row][0])} {table['title']}"
        kind = match_kind(mention, figure.mention, units)
        if mention.raw.strip() == figure.mention.raw.strip():
            kind = "exact"  # quoted as written, whichever way "1.000" is read
        if kind is not None:
            here = (figure.row in place.rows.cited) + (figure.column in place.columns.cited)
            matches.append((-here, -_RANK[kind], figure, kind))
    matches.sort(key=lambda match: match[:2])
    best: tuple | None = None
    best_key: tuple[int, int] | None = None
    for _, _, figure, kind in matches[:MAX_CELLS_PER_FIGURE]:
        context = tables.cell_context(table, figure.row, figure.column, side, place)
        key = (_CONTEXT_RANK[context.status], _RANK[kind])
        if best_key is None or key > best_key:
            best, best_key = (figure, kind, context), key
        if best_key == (_CONTEXT_RANK["consistent"], _RANK["exact"]):
            break
    if (
        best is not None
        and best[2].status == "conflicting"
        and len(matches) > MAX_CELLS_PER_FIGURE
        and not place.rows.cited
    ):
        reason = "the table has too many equal values to compare; pass row and column"
        best = (*best[:2], replace(best[2], status="weak", conflicts=(), reason=reason))
    return best


def _join_spaced(text: str, table: dict) -> str:
    """The claim text with "45 160" as one number (length kept) where the table holds that value."""
    values = {value for figure in table["figures"] for value in figure.mention.values}

    def join(match: re.Match) -> str:
        whole = float(match.group(0).replace(" ", "")) in values
        return match.group(0).replace(" ", "\u202f") if whole else match.group(0)

    return _SPACED_THOUSANDS.sub(join, text)


def _in_labels(table: dict, mention: NumberMention, place: tables.Cited | None = None) -> bool:
    """Whether a figure of the claim is part of a label ("Phase 3", "aged 18-59") rather than a value.

    With a place, only the labels of the rows and columns that the claim is about count.
    """
    if place is None:
        found = table["label_figures"]
    else:
        texts = [table["rows"][i][0] for i in place.rows.cited] + [table["header"][i] for i in place.columns.cited]
        found = [figure for text in texts for figure in _cell_mentions(text)]
    return any(match_kind(mention, figure, "") == "exact" for figure in found)


def _check_table_claim(
    item: dict,
    claim: dict,
    text: str,
    mentions: list[NumberMention],
    conn: sqlite3.Connection | None,
    cache: dict,
    cited_pages: tuple[int, int] | None,
) -> dict:
    """Check a claim against the cells of the stored table it cites."""
    table, failure = _cited_table(conn, claim, cache)
    place = None
    if table is not None:
        text = _join_spaced(text, table)
        mentions = extract_numbers(text)[0][:MAX_NUMBERS_PER_CLAIM]
        place, failure = _cited_place(table, claim, text, mentions)
    if table is None or place is None:
        item.update(
            status="citation_not_found",
            reason=failure,
            numbers=[{**_base_number(m), "found": None} for m in mentions],
        )
        return item
    pages = {"page_start": table["page"], "page_end": table["page"]}
    item["citation"] = {
        **_citation("table_id", table["report"]),
        "table_id": table["table_id"],
        "table_title": table["title"],
        **pages,
    }
    if not mentions:
        item.update(status="no_numbers", numbers=[])
        return item

    sides = claim_context.claim_sides(_context_mask(text), [(m.start, m.end) for m in mentions])
    numbers: list[dict] = []
    in_cells = 0
    for mention, side in zip(mentions, sides, strict=True):
        entry = _base_number(mention)
        best = _best_cell(table, mention, side, place)
        if best is not None and best[2].status == "conflicting" and _in_labels(table, mention, place):
            best = None  # "aged 6-11" in the column header, not the 6 of another row
        if best is not None:
            in_cells += 1
            figure, kind, context = best
            entry.update(
                found=True,
                match=kind,
                table_id=table["table_id"],
                **pages,
                row=table["rows"][figure.row][0][:MAX_LABEL_CHARS],
                column=table["header"][figure.column][:MAX_LABEL_CHARS],
                excerpt=table["rows"][figure.row][figure.column][:EXCERPT_CHARS],
                **_context_fields(context),
            )
        elif _in_labels(table, mention):
            entry.update(found=True, match="label", table_id=table["table_id"], **pages)
            entry.update(context="weak", context_reason="found in a label of the table, not in a value cell")
        else:
            entry["found"] = False
        if entry["found"] and cited_pages is not None:
            entry["page_match"] = _page_match(pages, cited_pages)
        numbers.append(entry)
    if not in_cells:
        # Numbers of labels alone ("Phase 3") do not support a claim about a value.
        numbers = [{**_base_number(m), "found": False} for m in mentions]
    return _finish(item, numbers, cited_pages, incomplete=False)


def _check_claim_safely(
    index: int,
    raw,
    conn: sqlite3.Connection | None,
    cache: dict,
    is_outside: Callable[[str], bool | None] | None = None,
) -> dict:
    """One claim's failure must not sink the batch: it becomes an invalid item."""
    try:
        return _check_claim(index, raw, conn, cache, is_outside)
    except Exception as exc:
        logger.warning("verify_claims: claim %d could not be checked (%s)", index, type(exc).__name__)
        return {"index": index, "status": "invalid", "reason": "could not be checked"}


def _check_claim(
    index: int,
    raw,
    conn: sqlite3.Connection | None,
    cache: dict,
    is_outside: Callable[[str], bool | None] | None = None,
) -> dict:
    claim, problem = _parse_claim(raw)
    if claim is None:
        return {"index": index, "status": "invalid", "reason": problem}

    # Page references are blanked before figures are read, so "(p. 12)" is never a figure.
    masked_text, page_refs, text_pages = _text_page_refs(claim["text"])
    mentions, ignored = extract_numbers(masked_text)
    ignored = page_refs + ignored
    claim_mentions = mentions[:MAX_NUMBERS_PER_CLAIM]
    item: dict = {"index": index, "claim": _echo(claim["text"])}
    if ignored:
        item["ignored_numbers"] = ignored[:MAX_IGNORED_SHOWN]
    if len(mentions) > MAX_NUMBERS_PER_CLAIM:
        item["numbers_truncated"] = True

    cited, cited_source = claim["pages"], "field"
    distinct_refs = set(text_pages)
    if cited is None and len(distinct_refs) == 1 and _valid_span(next(iter(distinct_refs))):
        cited, cited_source = next(iter(distinct_refs)), "text"
    if cited is not None:
        item["cited_pages"] = {"start": cited[0], "end": cited[1], "source": cited_source}

    if claim["table_id"] is not None:
        return _check_table_claim(item, claim, masked_text, claim_mentions, conn, cache, cited)

    citation, candidates, failure = _resolve(conn, claim, cache)
    if failure:
        status, reason = "citation_not_found", failure
        if is_outside is not None and failure == _URL_NOT_HELD and claim["report_id"] is None:
            status, reason = _outside_verdict(claim["url"], is_outside)
        item.update(
            status=status,
            reason=reason,
            numbers=[{**_base_number(m), "found": None} for m in claim_mentions],
        )
        return item

    item["citation"] = citation
    if not claim_mentions:
        item.update(status="no_numbers", numbers=[])
        return item

    sides = claim_context.claim_sides(_context_mask(masked_text), [(m.start, m.end) for m in claim_mentions])

    def choose(k: int, options: list[_Option]) -> tuple[_Option, claim_context.ContextResult]:
        """The candidate whose words agree best with the claim, among the first few; the page rank comes first."""
        best: tuple[_Option, claim_context.ContextResult] | None = None
        best_key: tuple[int, int] | None = None
        for option in options[:MAX_CONTEXT_TRIES]:
            result = _context_for(option, sides[k], cache)
            key = (-option.page_rank, _CONTEXT_RANK[result.status], _RANK[option.kind])
            if best_key is None or key > best_key:
                best, best_key = (option, result), key
        assert best is not None
        return best

    hits, cut_short = _scan(claim_mentions, candidates, citation, cache, cited, choose)
    if cut_short:
        citation["scan_truncated"] = True
        citation["scan_reason"] = _BUDGET_REASON
    # A figure not found in a scan that was cut short is unknown, not missing.
    incomplete = bool(citation.get("scan_truncated"))
    chunk_mode = citation["resolved_by"] == "chunk_id"
    numbers: list[dict] = []
    for mention, hit in zip(claim_mentions, hits, strict=True):
        entry = _base_number(mention)
        if hit is None:
            entry["found"] = None if incomplete else False
        else:
            passage, found, kind, context = hit
            entry.update(
                found=True,
                match=kind,
                chunk_id=passage["chunk_id"],
                chunk_index=passage["chunk_index"],
                page_start=passage["page_start"],
                page_end=passage["page_end"],
                excerpt=_excerpt(passage["text"], found.start, found.end),
            )
            if context is not None:
                entry.update(_context_fields(context))
            if chunk_mode:
                entry["in_cited_chunk"] = passage["chunk_id"] == citation["chunk_id"]
            if cited is not None:
                entry["page_match"] = _page_match(passage, cited)
        numbers.append(entry)

    return _finish(item, numbers, cited, incomplete)


class ClaimSession:
    """Checks claims against one read-only corpus connection and one shared scan budget."""

    def __init__(
        self,
        conn: sqlite3.Connection | None,
        cache: dict,
        is_outside: Callable[[str], bool | None] | None = None,
    ) -> None:
        self.available = conn is not None
        self._conn = conn
        self._cache = cache
        self._is_outside = is_outside

    def check(self, index: int, raw) -> dict:
        return _check_claim_safely(index, raw, self._conn, self._cache, self._is_outside)


@contextmanager
def claim_session(is_outside: Callable[[str], bool | None] | None = None) -> Iterator[ClaimSession]:
    """Open the corpus once for several checks; the connection closes on exit.

    `is_outside` tells a URL outside Sightline (see source_scope) from one Sightline
    does not hold. Without it, a URL that matches no report keeps citation_not_found.
    """
    try:
        conn: sqlite3.Connection | None = corpus.connect(readonly=True)
    except sqlite3.OperationalError:
        conn = None
    try:
        yield ClaimSession(conn, {"scan_budget": MAX_SCAN_CHUNKS_PER_CALL}, is_outside)
    finally:
        if conn is not None:
            conn.close()


def verify_claims(claims: list, *, is_outside: Callable[[str], bool | None] | None = None) -> dict:
    """Check each claim's figures against the passage it cites. One item per claim, in order."""
    claims = list(claims)
    with claim_session(is_outside) as session:
        corpus_available = session.available
        items = [session.check(index, raw) for index, raw in enumerate(claims)]

    summary: dict[str, int] = {status: 0 for status in STATUSES}
    for item in items:
        summary[item["status"]] += 1
    summary["claims"] = len(claims)
    summary["page_mismatch"] = sum(1 for item in items if item.get("page_mismatch"))
    page_note = (
        f"{summary['page_mismatch']} with figures on pages other than the cited one; "
        if summary["page_mismatch"]
        else ""
    )
    overall = (
        f"{summary['supported']} of {len(claims)} claims supported; "
        f"{summary['partially_supported']} partially supported; "
        f"{summary['context_conflict']} with a figure next to a different group, period or row (context_conflict); "
        f"{summary['not_found_in_source']} not found in source; "
        f"{summary['incomplete']} could not be fully checked (scan limit reached; cite the chunk_id instead); "
        f"{summary['citation_not_found']} citation not found; "
        f"{summary['outside_corpus']} outside Sightline, not checked (outside_corpus: neither supported nor false); "
        f"{summary['no_numbers']} without figures; "
        f"{page_note}"
        f"{summary['invalid']} invalid. "
        "Fix or remove every figure cited to Sightline that is not supported before finalising; "
        "outside_corpus is expected for items in the outside-context section; "
        "for citation_not_found read the reason, because an indicator source is checked with the indicator tools."
    )
    return {
        "items": items,
        "summary": summary,
        "overall": overall,
        "method_note": METHOD_NOTE,
        "corpus_available": corpus_available,
    }
