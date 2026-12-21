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

import logging
import re
import sqlite3
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from urllib.parse import urlsplit

from sightline_read import corpus
from sightline_read.corpus import strip_chunk_header
from sightline_read.response import clean_url, sanitize_passage, sanitize_text

MAX_CLAIMS = 30
MAX_CLAIM_CHARS = 1_000
MAX_NUMBERS_PER_CLAIM = 12
MAX_URL_CHARS = 500
MAX_REPORT_CHUNKS = 200
MAX_SCAN_CHUNKS_PER_CALL = 1_000
MAX_IGNORED_SHOWN = 12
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
    "treated as years and not checked."
)
STATUSES = (
    "supported",
    "partially_supported",
    "incomplete",
    "not_found_in_source",
    "citation_not_found",
    "no_numbers",
    "invalid",
)
_BUDGET_REASON = "scan budget exhausted; cite the chunk_id instead"
_CAP_REASON = "report has more chunks than one scan covers; cite the chunk_id instead"

_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_IGNORED_SPANS = (
    re.compile(r"\[\d+\]"),
    re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b"),
    re.compile(r"\b\d{1,2}/\d{1,2}/\d{2,4}\b"),
)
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


def _parse_claim(raw) -> tuple[dict | None, str | None]:
    if not isinstance(raw, dict):
        return None, "claim must be an object with text and a chunk_id, url or report_id"
    text = raw.get("text")
    if not isinstance(text, str) or not text.strip():
        return None, "text is required"
    if len(text) > MAX_CLAIM_CHARS:
        return None, f"text is longer than {MAX_CLAIM_CHARS} characters"
    ids: dict[str, int | None] = {}
    for key in ("chunk_id", "report_id"):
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
    return {
        "text": text,
        "chunk_id": ids["chunk_id"],
        "report_id": ids["report_id"],
        "url": (url or "").strip() or None,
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
        return None, [], "no citation given (chunk_id, url or report_id)"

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
                "url does not match a report in the corpus; cite the url or chunk_id returned by search_evidence",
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
        readings = sorted(((value, mention) for mention in mentions for value in mention.values), key=lambda p: p[0])
        cache[key] = {
            "chunk_id": candidate["chunk_id"],
            "chunk_index": candidate["chunk_index"],
            "page_start": candidate["page_start"],
            "page_end": candidate["page_end"],
            "text": text,
            "mentions": mentions,
            "values": [value for value, _ in readings],
            "by_value": [mention for _, mention in readings],
        }
    return cache[key]


def _window(passage: dict, lo: float, hi: float) -> list[NumberMention]:
    """Figures of the passage with a reading between lo and hi."""
    start = bisect_left(passage["values"], lo)
    end = bisect_right(passage["values"], hi)
    return passage["by_value"][start:end]


def _best_in_passage(claim: NumberMention, passage: dict) -> tuple[str, NumberMention] | None:
    """Strongest match kind for one claim figure in one passage, with the passage figure it matched.

    Only the figures inside the value windows where a match is possible are
    compared; match_kind still decides each candidate.
    """
    primary = claim.values[0]
    spans = [(primary, primary)]
    if claim.percent or claim.scale > 1:
        tolerance = 0.5 * 10**-claim.decimals + 1e-9
        spans.append(((claim.mantissa - tolerance) * claim.scale, (claim.mantissa + tolerance) * claim.scale))
        spans.append((claim.mantissa, claim.mantissa))
    best: tuple[str, NumberMention] | None = None
    for lo, hi in spans:
        margin = 1e-6 * max(1.0, abs(hi))
        for found in _window(passage, lo - margin, hi + margin):
            kind = match_kind(claim, found, passage["text"])
            if kind is not None and (best is None or _RANK[kind] > _RANK[best[0]]):
                best = (kind, found)
    return best


def _match(claim_mentions: list[NumberMention], prepared: list[dict], cited_id: int | None) -> list:
    """For each claim figure, (passage, found mention, kind) or None.

    The best passage is the one matching the most figures; ties go to the cited
    passage, then the lowest chunk_index. Figures missing there are taken from
    the other candidates in chunk_index order.
    """
    hits_per_passage: list[dict[int, tuple[str, NumberMention]]] = []
    for passage in prepared:
        hits: dict[int, tuple[str, NumberMention]] = {}
        for k, claim in enumerate(claim_mentions):
            best = _best_in_passage(claim, passage)
            if best is not None:
                hits[k] = best
        hits_per_passage.append(hits)

    if not any(hits_per_passage):
        return [None] * len(claim_mentions)
    best_index = max(
        range(len(prepared)),
        key=lambda i: (
            len(hits_per_passage[i]),
            prepared[i]["chunk_id"] == cited_id,
            -prepared[i]["chunk_index"],
        ),
    )

    result: list = []
    for k in range(len(claim_mentions)):
        hit = None
        if k in hits_per_passage[best_index]:
            kind, found = hits_per_passage[best_index][k]
            hit = (prepared[best_index], found, kind)
        else:
            for i, passage in enumerate(prepared):
                if k in hits_per_passage[i]:
                    kind, found = hits_per_passage[i][k]
                    hit = (passage, found, kind)
                    break
        result.append(hit)
    return result


def _scan(
    claim_mentions: list[NumberMention], candidates: list[dict], citation: dict, cache: dict
) -> tuple[list, bool]:
    """Match figures against the candidate passages; (hits, scan was cut short by the call budget).

    Chunk-mode citations scan at most three passages and are always served. Report-mode
    scans parse only chunks that are not yet cached while the per-call budget lasts; a
    chunk that would need a parse beyond the budget is skipped, but chunks already parsed
    are always matched. Results are cached per report and figure set.
    """
    if citation["resolved_by"] == "chunk_id":
        prepared = [_prepare(candidate, cache) for candidate in candidates]
        return _match(claim_mentions, prepared, citation["chunk_id"]), False

    key = ("match", citation["report_id"], tuple(claim_mentions))
    if key not in cache:
        prepared_passages: list[dict] = []
        skipped = False
        for candidate in candidates:
            if ("parsed", candidate["chunk_id"]) not in cache and cache["scan_budget"] <= 0:
                skipped = True
                continue
            prepared_passages.append(_prepare(candidate, cache))
        cache[key] = (_match(claim_mentions, prepared_passages, None), skipped)
    return cache[key]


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


def _check_claim_safely(index: int, raw, conn: sqlite3.Connection | None, cache: dict) -> dict:
    """One claim's failure must not sink the batch: it becomes an invalid item."""
    try:
        return _check_claim(index, raw, conn, cache)
    except Exception as exc:
        logger.warning("verify_claims: claim %d could not be checked (%s)", index, type(exc).__name__)
        return {"index": index, "status": "invalid", "reason": "could not be checked"}


def _check_claim(index: int, raw, conn: sqlite3.Connection | None, cache: dict) -> dict:
    claim, problem = _parse_claim(raw)
    if claim is None:
        return {"index": index, "status": "invalid", "reason": problem}

    mentions, ignored = extract_numbers(claim["text"])
    claim_mentions = mentions[:MAX_NUMBERS_PER_CLAIM]
    item: dict = {"index": index, "claim": _echo(claim["text"])}
    if ignored:
        item["ignored_numbers"] = ignored[:MAX_IGNORED_SHOWN]
    if len(mentions) > MAX_NUMBERS_PER_CLAIM:
        item["numbers_truncated"] = True

    citation, candidates, failure = _resolve(conn, claim, cache)
    if failure:
        item.update(
            status="citation_not_found",
            reason=failure,
            numbers=[{**_base_number(m), "found": None} for m in claim_mentions],
        )
        return item

    item["citation"] = citation
    if not claim_mentions:
        item.update(status="no_numbers", numbers=[])
        return item

    hits, cut_short = _scan(claim_mentions, candidates, citation, cache)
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
            passage, found, kind = hit
            entry.update(
                found=True,
                match=kind,
                chunk_id=passage["chunk_id"],
                chunk_index=passage["chunk_index"],
                page_start=passage["page_start"],
                page_end=passage["page_end"],
                excerpt=_excerpt(passage["text"], found.start, found.end),
            )
            if chunk_mode:
                entry["in_cited_chunk"] = passage["chunk_id"] == citation["chunk_id"]
        numbers.append(entry)

    found_count = sum(1 for number in numbers if number["found"])
    if found_count == len(numbers):
        status = "supported"
    elif incomplete:
        status = "incomplete"
    elif found_count:
        status = "partially_supported"
    else:
        status = "not_found_in_source"
    item.update(status=status, numbers=numbers)
    return item


def verify_claims(claims: list) -> dict:
    """Check each claim's figures against the passage it cites. One item per claim, in order."""
    claims = list(claims)
    try:
        conn: sqlite3.Connection | None = corpus.connect(readonly=True)
    except sqlite3.OperationalError:
        conn = None
    corpus_available = conn is not None
    cache: dict = {"scan_budget": MAX_SCAN_CHUNKS_PER_CALL}
    try:
        items = [_check_claim_safely(index, raw, conn, cache) for index, raw in enumerate(claims)]
    finally:
        if conn is not None:
            conn.close()

    summary: dict[str, int] = {status: 0 for status in STATUSES}
    for item in items:
        summary[item["status"]] += 1
    summary["claims"] = len(claims)
    overall = (
        f"{summary['supported']} of {len(claims)} claims supported; "
        f"{summary['partially_supported']} partially supported; "
        f"{summary['not_found_in_source']} not found in source; "
        f"{summary['incomplete']} could not be fully checked (scan limit reached; cite the chunk_id instead); "
        f"{summary['citation_not_found']} citation not found; "
        f"{summary['no_numbers']} without figures; "
        f"{summary['invalid']} invalid. "
        "Fix or remove every figure that is not supported before finalising."
    )
    return {
        "items": items,
        "summary": summary,
        "overall": overall,
        "method_note": METHOD_NOTE,
        "corpus_available": corpus_available,
    }
