"""Deterministic evidence bundle for SITREP sections.

Pure helpers: topic parsing, per-section passage selection from the local
corpus, indicator compaction and size fitting. No network calls. Every search
is country-filtered; the caller supplies the ``search`` callable (defaults to
``corpus.search``).
"""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Any

from sightline_read import corpus

MAX_SECTIONS = 12
PASSAGES_PER_SECTION = 5
MAX_PER_REPORT = 2
RECENT_DAYS = 90
MIN_PASSAGES_FIRST_PASS = 3
# One search per candidate query and pass: ten hits, at most four per report, so one long
# report cannot take the whole page and the requested country's other reports still get in.
SEARCH_LIMIT = 10
SEARCH_PER_REPORT = 4
DEFAULT_TOPICS = (
    "situation overview",
    "humanitarian needs",
    "displacement and protection",
    "funding and access",
)

TOPIC_TERMS: dict[str, str] = {
    "situation overview": "crisis conflict disaster affected displaced killed emergency deteriorating",
    "humanitarian needs": "need assistance severity food health water shelter malnutrition",
    "displacement and protection": "displaced displacement refugees returnees protection violence civilians",
    "funding and access": "funding funded requirements appeal gap access constraints response",
}

_WORD_RE = re.compile(r"[\w\u00c0-\u024f]+")
_DOTTED_LEADER_RE = re.compile(r"\.{4,}|(?:\. ){4,}")
_LINK_RE = re.compile(r"https?://")
_OMITTED_NOTE = (
    "Cut to fit the response size limit. Read more with search_evidence and "
    "get_report_passages (evidence) or list_indicators (indicator rows)."
)
_TOPIC_MAX_CHARS = 120
_WORDS_MAX = 8
_FOCUS_WORDS_MAX = 8

Passage = dict[str, Any]
SearchFn = Callable[..., dict]


def _dedupe_ci(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = value.lower()
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def parse_topics(sections: str) -> tuple[list[str], list[str]]:
    """Split the free-text ``sections`` argument into (kept topics, dropped topics)."""
    parts = re.split(r"[,;\n]", sections or "")
    cleaned = []
    for part in parts:
        topic = " ".join(part.split())[:_TOPIC_MAX_CHARS].strip()
        if topic:
            cleaned.append(topic)
    topics = _dedupe_ci(cleaned) or list(DEFAULT_TOPICS)
    return topics[:MAX_SECTIONS], topics[MAX_SECTIONS:]


def _words(text: str) -> list[str]:
    return [w for w in _WORD_RE.findall(text or "") if len(w) > 2 and w.lower() not in corpus.STOPWORDS]


def or_query(topic: str, focus: str = "") -> str:
    """OR-joined search terms: focus words, then curated or topic words."""
    focus_words = _dedupe_ci(_words(focus))[:_FOCUS_WORDS_MAX]
    topic_key = " ".join((topic or "").split()).lower()
    term_source = TOPIC_TERMS.get(topic_key, topic or "")
    topic_words = _dedupe_ci(_words(term_source))[:_WORDS_MAX]
    merged = _dedupe_ci([*focus_words, *topic_words])
    if not merged:
        return f"{focus} {topic}".strip()
    return " OR ".join(merged)


def is_low_value(text: str) -> bool:
    """True for contents pages (dotted leaders) and bibliographies (several links)."""
    body = text or ""
    if len(_DOTTED_LEADER_RE.findall(body)) >= 2:
        return True
    return len(_LINK_RE.findall(body)) >= 2


def _is_primary(item: dict, primary: set[str]) -> bool:
    countries = item.get("countries") or []
    return bool(countries) and str(countries[0]).lower() in primary


def _is_market_price(row: dict) -> bool:
    """WFP-style market price rows: tier 1 but measure_type "index"."""
    return row.get("tier") == "tier_1_core" and row.get("measure_type") == "index"


def select_passages(
    items: Iterable[dict],
    *,
    limit: int = PASSAGES_PER_SECTION,
    per_report: int = MAX_PER_REPORT,
    taken: Iterable[dict] = (),
) -> list[dict]:
    """Pick up to ``limit`` passages from ``items``, in the order given.

    ``taken`` passages count toward the limit, the per-report cap and the chunk dedupe.
    """
    taken_list = list(taken)
    seen_chunks = {p.get("chunk_id") for p in taken_list if p.get("chunk_id") is not None}
    per_report_count: dict = {}
    for p in taken_list:
        per_report_count[p.get("report_id")] = per_report_count.get(p.get("report_id"), 0) + 1

    chosen: list[dict] = []
    for item in items:
        if len(taken_list) + len(chosen) >= limit:
            break
        cid = item.get("chunk_id")
        if cid is not None and cid in seen_chunks:
            continue
        rid = item.get("report_id")
        if per_report_count.get(rid, 0) >= per_report:
            continue
        chosen.append(item)
        if cid is not None:
            seen_chunks.add(cid)
        per_report_count[rid] = per_report_count.get(rid, 0) + 1
    return chosen


def _unseen(items: Iterable[dict], seen: set) -> list[dict]:
    """Items whose chunk is not in ``seen`` yet; marks the returned chunks as seen."""
    fresh: list[dict] = []
    for item in items:
        cid = item.get("chunk_id")
        if cid is not None:
            if cid in seen:
                continue
            seen.add(cid)
        fresh.append(item)
    return fresh


def _passage(item: dict, primary: set[str]) -> Passage:
    out: Passage = {
        "title": (item.get("title") or "")[:250],
        "url": item.get("url") or "",
        "date": item.get("published_at") or "",
        "source": item.get("source_name") or "",
        "snippet": (item.get("snippet") or "")[:400],
        "report_id": item.get("report_id"),
        "chunk_id": item.get("chunk_id"),
    }
    for key in ("page_start", "page_end"):
        if item.get(key) is not None:
            out[key] = item[key]
    if not _is_primary(item, primary):
        countries = item.get("countries") or []
        out["primary_country"] = str(countries[0]) if countries else ""
    return out


def gather_section(
    topic: str,
    *,
    focus: str,
    countries: list[str],
    now: datetime,
    search: SearchFn = corpus.search,
) -> list[dict]:
    """Passages for one section. Always country-filtered; [] when no country is given.

    Two passes over the same candidate queries (recent window first, then all dates).
    The first pass reads only the requested country's own reports: a "primary" passage
    has the requested country as the first entry of its countries. The second pass
    adds "shared" passages from reports that list another country first (for example a
    global report that also covers Sudan); they only fill places the primary passages
    leave, and carry ``primary_country``. A section runs at most eight searches. Low-value
    passages (contents pages, bibliographies) are used only when nothing else is found.
    """
    if not countries:
        return []
    primary: set[str] = set()
    for country in countries:
        primary.update(name.lower() for name in corpus.country_variants(country))
    recent_from = (now - timedelta(days=RECENT_DAYS)).date().isoformat()
    focus_text = (focus or "").strip()

    candidates: list[tuple[str, str]] = []
    for option in (
        (or_query(topic, focus_text), recent_from),
        (or_query(topic), recent_from),
        (or_query(topic, focus_text), ""),
        (or_query(topic), ""),
    ):
        if option not in candidates:
            candidates.append(option)

    picked: list[dict] = []
    shared: list[dict] = []
    low_primary: list[dict] = []
    low_shared: list[dict] = []
    seen: set = set()

    def room_left() -> bool:
        return len(picked) + len(select_passages(shared, taken=picked)) < PASSAGES_PER_SECTION

    for primary_only in (True, False):
        for query, date_from in candidates:
            if not room_left():
                break
            filters = corpus.SearchFilters(
                countries=list(countries),
                date_from=date_from,
                primary_only=primary_only,
                per_report=SEARCH_PER_REPORT,
            )
            items = search(query, filters=filters, limit=SEARCH_LIMIT).get("items") or []
            if primary_only:
                items = [it for it in items if _is_primary(it, primary)]
            fresh = _unseen(items, seen)
            normal = [it for it in fresh if not is_low_value(it.get("snippet") or "")]
            low = [it for it in fresh if is_low_value(it.get("snippet") or "")]
            picked.extend(select_passages([it for it in normal if _is_primary(it, primary)], taken=picked))
            shared.extend(it for it in normal if not _is_primary(it, primary))
            low_primary.extend(it for it in low if _is_primary(it, primary))
            low_shared.extend(it for it in low if not _is_primary(it, primary))

    chosen = [*picked, *select_passages(shared, taken=picked)]
    if not chosen:
        chosen = select_passages([*low_primary, *low_shared])
    return [_passage(item, primary) for item in chosen]


def compact_indicator(row: dict) -> dict:
    """Indicator row trimmed to the fields a reader needs; optional fields only when informative."""
    out: dict[str, Any] = {
        key: row.get(key)
        for key in ("indicator", "value", "unit", "measure_type", "tier", "source", "source_url", "as_of_date")
    }
    for key in ("round", "admin_pcode"):
        if row.get(key) not in (None, ""):
            out[key] = row[key]
    period = row.get("reference_period")
    if isinstance(period, dict) and period.get("start") != period.get("end"):
        out["reference_period"] = period
    if row.get("provenance_complete") is False:
        out["provenance_complete"] = False
    return out


def _size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, default=str))


def fit(bundle: dict, max_chars: int) -> dict:
    """Copy of ``bundle`` trimmed to ``max_chars`` of JSON, recording what was cut in ``omitted``."""
    out = copy.deepcopy(bundle)
    evidence: dict = out.get("evidence") or {}
    indicators: list = out.get("indicators") or []
    cut = {"passages": 0, "rows": 0}
    base_omitted = copy.deepcopy(bundle.get("omitted"))

    def measure() -> int:
        if cut["passages"] or cut["rows"]:
            block = dict(base_omitted) if isinstance(base_omitted, dict) else {}
            base_note = block.get("note")
            note = " ".join(str(n) for n in (base_note, _OMITTED_NOTE) if n)
            block.update(evidence_passages=cut["passages"], indicator_rows=cut["rows"], note=note)
            out["omitted"] = block
        candidate = {**out, "evidence": evidence, "indicators": indicators}
        return _size(candidate)

    def drop_passage(threshold: int) -> bool:
        counts = [(len(passages), idx, topic) for idx, (topic, passages) in enumerate(evidence.items())]
        if not counts:
            return False
        most, _, topic = max(counts, key=lambda c: (c[0], c[1]))
        if most <= threshold:
            return False
        evidence[topic].pop()
        cut["passages"] += 1
        return True

    def drop_row(match: Callable[[dict], bool]) -> bool:
        for idx in range(len(indicators) - 1, -1, -1):
            if match(indicators[idx]):
                del indicators[idx]
                cut["rows"] += 1
                return True
        return False

    while measure() > max_chars and drop_passage(MIN_PASSAGES_FIRST_PASS):
        pass
    while measure() > max_chars and drop_row(lambda row: row.get("tier") == "tier_3_telemetry"):
        pass
    while measure() > max_chars and drop_row(lambda row: row.get("tier") == "tier_2_context"):
        pass
    while measure() > max_chars and drop_row(_is_market_price):
        pass
    while measure() > max_chars and drop_passage(1):
        pass

    return out
