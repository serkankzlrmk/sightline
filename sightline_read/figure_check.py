"""
sightline_read.figure_check — how many figures of a finished SITREP draft were
found in the source they cite, counted per section.

Deterministic and read-only: no network call and no model call. Each figure is
looked up with the same rules as `verify_claims` when its source is a report in
the corpus, and in the indicator store when it cites an indicator source. The
result is advice. A figure found as text can still belong to another row, place
or period, and "not checked" means unknown, never wrong.
"""

from __future__ import annotations

import datetime as dt
import re
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from sightline_read import country_mentions, indicator_match, verify
from sightline_read import external_draft as draft
from sightline_read.response import sanitize_passage

VERDICTS = ("confirmed", "conflicting", "not_checked", "outside", "not_found", "uncited")
_PROBLEM_ORDER = ("conflicting", "not_found", "uncited", "not_checked")
MAX_CHECKS = 150
# Sources read for one sentence or table row; a figure not found in them is then not checked.
MAX_SOURCES = 8
MAX_SECTIONS = 25
MAX_PROBLEMS = 15
MAX_FIGURES_PER_PROBLEM = 5
MAX_FIGURE_CHARS = 40
MAX_HEADING_CHARS = 120
MAX_SENTENCE_CHARS = 160
NO_HEADING = "(no heading)"
NOTE = (
    "Advice only; it does not change the score. confirmed means the figure was found as text in the cited "
    "source, not that its meaning is right. not_checked means unknown, not wrong. Use verify_claims to see "
    "the excerpt behind a figure."
)

_CHUNK_REF = re.compile(r"\(?\bchunk(?:_id|\s?id)?[ \t]?[:=#]?[ \t]?(\d{1,18})\b\)?", re.IGNORECASE | re.ASCII)
# A source named in words, without a link: the citation checks accept it, but it cannot be looked up.
_WORD_SOURCE = re.compile(r"source:|hdx|reliefweb\.int/", re.IGNORECASE)
_TABLE_RULE = re.compile(r"[ \t]*\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*")
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+")
# "approx. 5,000", "vs. 900", "J. Smith": the full stop does not end the sentence.
_ABBREVIATION = re.compile(
    r"(?:(?<!\w)(?:approx|ca|cf|dr|e\.g|env|est|fig|gen|i\.e|incl|mr|mrs|ms|prof|st|vs|örn|yakl)|(?<!\w)[A-Z])\.$",
    re.IGNORECASE,
)
_NUMBER_WORD = re.compile(r"(?<!\w)(?:no|nos|nr)\.$", re.IGNORECASE)
# Text in brackets stays in one sentence. Bounded, so an open bracket is not rescanned.
_BRACKETED = re.compile(r"\([^()]{0,300}\)|\[[^\[\]]{0,300}\]")
# A link in round brackets is a reference: "([OCHA Flash Update 12](url))".
_REFERENCE_LINK = re.compile(r"\(\[([^\[\]]{1,300})\]\((?:https?://|www\.)[^\s()<>\[\]]+\)\)", re.IGNORECASE)
_OTHER_MARKER = re.compile(r"<sup>[ \t]?\[?(\d{1,4})\]?[ \t]?</sup>|【(\d{1,4})[^【】\r\n]{0,40}】", re.IGNORECASE)
_REFERENCE_LINE = re.compile(r"[ ]{0,3}(?:[-*+][ \t]+)?\[\^?(\d{1,4})\]:?[ \t]+(.*)")
_SOURCE_LABEL = re.compile(r"[\s*_(]{0,9}(?:sources?|kaynak(?:lar)?|fuentes?)\b", re.IGNORECASE)
_MONTHS = (
    r"(?:January|February|March|April|May|June|July|August|September|October|November|December"
    r"|(?:Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)\b\.?"
    r"|janvier|février|mars|avril|mai|juin|juillet|août|septembre|octobre|novembre|décembre"
    r"|enero|febrero|marzo|abril|mayo|junio|julio|agosto|septiembre|octubre|noviembre|diciembre"
    r"|Ocak|Şubat|Mart|Nisan|Mayıs|Haziran|Temmuz|Ağustos|Eylül|Ekim|Kasım|Aralık)(?!\w)"
)
_DAY_NUMBER = r"(?:0?[1-9]|[12]\d|3[01])"
_DAYS = rf"(?<![\w.,]){_DAY_NUMBER}(?:st|nd|rd|th|er)?(?:\s?(?:[-–]|to|and|et|ve)\s?{_DAY_NUMBER}(?:st|nd|rd|th)?)?"
# Numbers that count nothing: the day of a written date, a time, "Phase 3", "COVID-19", "No. 12".
# Kept narrow: a figure left out here is not reported anywhere, while a label taken for a figure is seen.
_LABEL_NUMBERS = (
    re.compile(rf"{_DAYS}\s(?:de\s)?{_MONTHS}"),
    re.compile(rf"(?<!\w){_MONTHS}\s{_DAYS}(?=,?\s\d{{4}}(?!\w)|[.;:)\]]?(?:\s*$|[.;:)\]]\s)|,\s)"),
    re.compile(
        r"(?<!\w)(?:phases?|faz|aşama|fase)\s\d(?!\d|[.,]\d)(?:\+|[-–/]\d(?!\d|[.,]\d)"
        r"|\s(?:and|or|et|ou|to|ve|y)\s\d(?=\s*$|\s?[.,;:)](?!\d)|\s(?:and|or)\s(?:above|higher)))*",
        re.IGNORECASE,
    ),
    re.compile(r"(?<!\w)covid[-\s]?19(?!\w)", re.IGNORECASE),
    re.compile(r"(?<![\w.,:/])(?:24/7|(?:[01]\d|2[0-3]):[0-5]\d)(?![\w:/])"),
    re.compile(r"(?<!\w)[A-Z][^\W\d_]{0,30}\s(?:[Nn]o|[Nn]r)\.\s?\d{1,5}(?!\w)|(?:n°|№|#)\s?\d{1,5}(?!\w)"),
    re.compile(r"(?<!\w)(?:Update|Bulletin|Resolution|Round)\s\d{1,4}(?![\w%]|[.,]\d)"),
)
# "55 300": plain spaces between groups of three digits.
_SPACED_GROUPS = re.compile(r"(?<![\d.,])\d{1,3}(?: \d{3})+(?!\d)")
# "December 12 300 people", "COVID-19 300 clinics": the first number is not part of the figure.
_LABEL_BEFORE = re.compile(rf"(?:(?<!\w){_MONTHS}\s|(?i:covid[-\s]?|phases?\s))$")
# "1.500" is 1,500 in Turkish and Spanish text and 1.5 in English text.
_AMBIGUOUS = re.compile(r"\d{1,3}\.\d{3}")
_SOURCE_WORDS = frozenset(word for title in draft.SOURCE_TITLES for word in draft._fold(title).split() if len(word) > 2)
_SOURCE_TITLE_FILLERS = frozenset(
    "a all and bibliography cited consulted data des et key la les list liste main notes of the used utilisées utilizadas "
    "ve y citations source &".split()
)
_SPACES = re.compile(r"[ \t\r\n]+")


class _Token(NamedTuple):
    """A citation in the draft: a URL, a chunk id, a page reference, or a marker that has no URL."""

    start: int
    kind: str  # url, chunk, page or unresolved
    value: Any


@dataclass
class _Unit:
    """One sentence or one table row."""

    row: int
    start: int
    end: int
    tokens: list[_Token] = field(default_factory=list)
    around: tuple[int, int] = (0, 0)  # the paragraph, or the header of the table


class _Verdict(NamedTuple):
    result: str
    reason: str = ""
    page_mismatch: bool = False


@dataclass(frozen=True)
class _Row:
    heading: str
    start: int
    is_title: bool = False


# ── reading the draft ──────────────────────────────────────────────────────


def _is_reference_title(title: str) -> bool:
    """The first or last part of a title is only about sources: "Sources", "8. Sources and references".

    Stricter than the gate's own test, which also matches "Funding and resources":
    a section taken for a source list is not counted.
    """
    parts = [part.split() for part in draft._SEGMENT_SPLIT.split(draft._fold(draft._clean_title(title)).strip(" *_#"))]
    parts = [part for part in parts if part]
    return any(
        _SOURCE_WORDS.intersection(part) and all(word in _SOURCE_WORDS | _SOURCE_TITLE_FILLERS for word in part)
        for part in (parts[:1] + parts[-1:])
    )


def _lists_links(body: str) -> bool:
    lines = [line for line in body.splitlines() if line.strip()]
    entries = sum(1 for line in lines if (entry := draft._source_entry(line)) and draft._urls_in(entry[1]))
    return entries * 2 > len(lines)


def _reference_sections(sections: list[draft.Section]) -> list[draft.Section]:
    """The outermost source lists, by title, or by content when the title starts with "sources"."""

    def is_reference(section: draft.Section) -> bool:
        if section is sections[0] and len(sections) > 1 and sections[1].start < section.end:
            return False  # the title of the whole draft
        if draft._title_key_figures(section.heading):
            return False
        if _is_reference_title(section.heading):
            return True
        words = re.findall(r"[^\W\d_]+", draft._fold(section.heading))
        return bool(words) and (words[0] == "source" or words[0] in _SOURCE_WORDS) and _lists_links(section.body)

    return draft._top_level(sections, is_reference)


class _Spans:
    """Merged spans with a fast lookup."""

    def __init__(self, spans: list[tuple[int, int]]) -> None:
        self.starts: list[int] = []
        self.ends: list[int] = []
        for start, end in sorted(spans):
            if self.ends and start < self.ends[-1]:
                self.ends[-1] = max(self.ends[-1], end)
            else:
                self.starts.append(start)
                self.ends.append(end)

    def holds(self, start: int, end: int) -> bool:
        index = bisect_right(self.starts, start) - 1
        return index >= 0 and end <= self.ends[index]


def _blank_spans(text: str, spans: list[tuple[int, int]]) -> str:
    """The text with the spans replaced by spaces; line breaks and length are kept."""
    pieces: list[str] = []
    position = 0
    for start, end in sorted(spans):
        if end <= position:
            continue
        start = max(start, position)
        pieces.append(text[position:start])
        pieces.append(re.sub(r"[^\r\n]", " ", text[start:end]))
        position = end
    pieces.append(text[position:])
    return "".join(pieces)


def _hidden_spans(text: str, sections: list[draft.Section]) -> list[tuple[int, int]]:
    """Sources, outside context, code fences and heading lines: no figure is read there."""
    references = _reference_sections(sections)
    spans = [(s.start, s.end) for s in [*references, *draft._top_level(sections, draft._is_external)]]
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    bare = [line.rstrip("\r\n") for line in lines]
    spans += [(offsets[i], offsets[i + 1]) for i, fenced in enumerate(draft._fence_mask(bare)) if fenced]
    # A source list without a heading: footnotes anywhere, other entries only at the end of the draft.
    at_end = not references
    for i in range(len(bare) - 1, -1, -1):
        match = _REFERENCE_LINE.match(bare[i])
        is_entry = match is not None and bool(draft._urls_in(match.group(2)))
        at_end = at_end and (is_entry or not bare[i].strip())
        if is_entry and (at_end or "]:" in bare[i][: match.start(2)]):
            spans.append((offsets[i], offsets[i + 1]))
    starts = {section.start for section in sections}
    spans += [
        (offsets[first], offsets[after]) for first, after, *_ in draft._headings(bare) if offsets[first] in starts
    ]
    return spans


def _rows(sections: list[draft.Section]) -> list[_Row]:
    """The sections reported on: the highest heading level that holds more than one section.

    A single title over the sections is not one of them, but text directly under it is counted there.
    """
    hidden = [*_reference_sections(sections), *draft._top_level(sections, draft._is_external)]
    covered = _Spans([(section.start, section.end) for section in hidden])
    shown = [section for section in sections if not covered.holds(section.start, section.start + 1)]
    levels = sorted({section.level for section in shown})
    chosen = 0
    while chosen + 1 < len(levels) and sum(1 for section in shown if section.level <= levels[chosen]) == 1:
        chosen += 1
    rows = [_Row(NO_HEADING, 0, True)]
    for section in shown:
        if section.level <= levels[chosen]:
            rows.append(_Row(section.heading, section.start, section.level < levels[chosen]))
    return rows


def _reference_lines(text: str) -> dict[str, str]:
    """The URL of each "[1] ... url" or "[^1]: ... url" line, for a source list without a heading."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        match = _REFERENCE_LINE.match(line)
        urls = draft._urls_in(match.group(2)) if match else []
        if urls:
            found.setdefault(str(int(match.group(1))), urls[0])
    return found


def _distinct(tokens: list[_Token]) -> list[_Token]:
    """The citations without repeats, at most one more than are read, and the page references."""
    seen: dict[tuple[str, Any], _Token] = {}
    kept = 0
    for token in tokens:
        key = (token.kind, token.value)
        if key in seen or (token.kind != "page" and kept > MAX_SOURCES):
            continue
        kept += token.kind != "page"
        seen[key] = token
    return list(seen.values())


def _tokens(text: str, lookup: Callable[[str], str | None]) -> tuple[list[_Token], str]:
    """Every citation of the draft by position, and the text with the citations blanked."""
    tokens: list[_Token] = []

    def take(pattern: re.Pattern, source: str, read: Callable[[re.Match], int]) -> str:
        spans = [(match.start(), match.start() + read(match)) for match in pattern.finditer(source)]
        return _blank_spans(source, spans)

    def linked(match: re.Match) -> int:
        tokens.append(_Token(match.start(), "url", draft._urls_in(match.group(0))[0]))
        return len(match.group(0))

    def bare_url(match: re.Match) -> int:
        tokens.append(_Token(match.start(), "url", draft._clean_url(match.group(0))))
        return len(match.group(0).rstrip(".,;:!?"))

    def page(match: re.Match) -> int:
        span = (int(match.group(1)), int(match.group(2) or match.group(1)))
        tokens.append(_Token(match.start(), "page", span))
        return 0

    def marker(match: re.Match) -> int:
        for number in draft._marker_numbers(match.group(0))[: MAX_SOURCES + 1]:
            url = lookup(number)
            tokens.append(_Token(match.start(), "url", url) if url else _Token(match.start(), "unresolved", number))
        return len(match.group(0))

    def other_marker(match: re.Match) -> int:
        number = str(int(match.group(1) or match.group(2)))
        url = lookup(number)
        # A superscript without a source can also be a unit, as in km<sup>2</sup>.
        if url or match.group(2):
            tokens.append(_Token(match.start(), "url", url) if url else _Token(match.start(), "unresolved", number))
        return len(match.group(0))

    def chunk(match: re.Match) -> int:
        tokens.append(_Token(match.start(), "chunk", int(match.group(1))))
        return len(match.group(0))

    text = take(draft._LINKED_MARKER, text, linked)
    text = take(_REFERENCE_LINK, text, linked)
    text = take(_OTHER_MARKER, text, other_marker)
    text = take(draft._URL, text, bare_url)
    take(verify._PAGE_REF, text, page)
    text = take(draft._MARKER, text, marker)
    text = take(_CHUNK_REF, text, chunk)
    text = take(verify._PAGE_REF, text, lambda match: len(match.group(0)))
    tokens.sort(key=lambda token: token.start)
    return tokens, text


def _blocks(text: str) -> Iterator[tuple[str, int, int]]:
    """("text", start, end) for a paragraph or list item, ("table", start, end) for a table row.

    ("header", ...) is the header of a table and ("gap", ...) marks its end.
    """
    lines = text.splitlines(keepends=True)
    position = 0
    begin: int | None = None
    in_table = False
    for index, line in enumerate(lines):
        start, position = position, position + len(line)
        stripped = line.strip()
        following = lines[index + 1] if index + 1 < len(lines) else ""
        is_rule = "|" in line and "-" in line and _TABLE_RULE.fullmatch(line.rstrip("\r\n")) is not None
        is_header = (
            "|" in line
            and "|" in following
            and "-" in following
            and _TABLE_RULE.fullmatch(following.rstrip("\r\n")) is not None
        )
        table_line = is_rule or is_header or stripped.startswith("|") or (in_table and "|" in line)
        item = draft._LIST_ITEM.match(line)
        if begin is not None and (not stripped or table_line or item is not None):
            yield "text", begin, start
            begin = None
        if table_line:
            in_table = True
            if not is_rule:
                yield "header" if is_header else "table", start, position
            continue
        if in_table:
            in_table = False
            yield "gap", start, start
        if stripped and begin is None:
            begin = start + (item.start(1) if item is not None else 0)
    if begin is not None:
        yield "text", begin, position


def _sentence_gaps(block: str) -> list[tuple[int, int]]:
    """The white space between two sentences."""
    kept = [(match.start(), match.end()) for match in _BRACKETED.finditer(block)]
    kept_starts = [start for start, _ in kept]
    gaps = []
    for match in _SENTENCE_END.finditer(block):
        start, after = match.start(), match.end()
        inside = bisect_right(kept_starts, start) - 1
        if inside >= 0 and start < kept[inside][1]:
            continue
        following = block[after : after + 1]
        before = block[max(0, start - 12) : start]
        if following.islower() or _ABBREVIATION.search(before):
            continue
        if following.isdigit() and _NUMBER_WORD.search(before):
            continue
        gaps.append((start, after))
    return gaps


def _units(masked: str, tokens: list[_Token], rows: list[_Row]) -> list[_Unit]:
    """Sentences and table rows in order, each with its citations."""
    row_starts = [row.start for row in rows]
    token_starts = [token.start for token in tokens]
    units: list[_Unit] = []
    table: list[_Unit] = []
    table_ended = False
    header = (0, 0)
    header_tokens: list[_Token] = []

    def within(start: int, end: int) -> list[_Token]:
        return tokens[bisect_right(token_starts, start - 1) : bisect_right(token_starts, end - 1)]

    for kind, start, end in _blocks(masked):
        if kind == "gap":
            table_ended = True
            continue
        if kind == "header":
            header, header_tokens = (start, end), _distinct(within(start, end))
            table, table_ended = [], False
            continue
        row = bisect_right(row_starts, start) - 1
        if kind == "table":
            if table_ended:
                table, table_ended = [], False
            if not table and header[1] < start and masked[header[1] : start].count("\n") > 1:
                header, header_tokens = (0, 0), []
            # A source named in the header covers the rows without one. The list is shared, never changed.
            unit = _Unit(row, start, end, _distinct(within(start, end)) or header_tokens, header)
            table.append(unit)
            units.append(unit)
            continue
        found = within(start, end)
        # A line such as "Source: [1]" under a table is the citation of its uncited rows.
        if table and found and not masked[table[-1].end : start].strip():
            touching = "\n" not in masked[table[-1].end : start]
            if (touching or _SOURCE_LABEL.match(masked, start, end)) and not verify.extract_numbers(masked[start:end])[
                0
            ]:
                shared = _distinct(found)
                for unit in table:
                    unit.tokens = unit.tokens or shared
        table, table_ended = [], False
        block = masked[start:end]
        sentences: list[_Unit] = []
        position = 0
        gaps = _sentence_gaps(block)
        for gap_start, gap_end in [*gaps, (len(block), len(block))]:
            if not block[position:gap_start].strip():
                if sentences:
                    sentences[-1].tokens += within(start + position, start + gap_end)
                position = gap_end
                continue
            unit = _Unit(
                row, start + position, start + gap_start, within(start + position, start + gap_start), (start, end)
            )
            if sentences:
                between = within(sentences[-1].end, start + position)
                # "8 people. [1] Next": the marker belongs to the sentence before it, unless that one has its own.
                (sentences[-1] if not sentences[-1].tokens else unit).tokens[:0] = between
            sentences.append(unit)
            position = gap_end
        if sentences:
            sentences[-1].tokens += within(sentences[-1].end, end)
        units += sentences
    return units


# ── judging one figure ─────────────────────────────────────────────────────


class _Checker:
    """Looks figures up in the sources of their unit, within one budget for the whole draft."""

    def __init__(
        self, session, table, is_outside: Callable[[str], bool | None], sections: list[draft.Section], text: str
    ):
        self.text = text
        self.session = session
        self.table = table
        self.is_outside = is_outside
        self.sections = sections
        self.outside_cache: dict[str, bool | None] = {}
        self.around_cache: dict[tuple[int, int], set[str]] = {}
        self.checks = 0

    def _countries(self, unit: _Unit, sentence: str) -> set[str]:
        """Countries named by the sentence, else by its paragraph and the nearest heading that names one."""
        named = country_mentions.named_countries(sentence)
        if named:
            return named
        if unit.around not in self.around_cache:
            self.around_cache[unit.around] = country_mentions.named_countries(self.text[slice(*unit.around)])
        around = self.around_cache[unit.around]
        for section in reversed(self.sections):
            if section.start <= unit.start < section.end:
                named = country_mentions.named_countries(section.heading)
                if named:
                    break
        return named | around

    def _outside(self, url: str) -> bool | None:
        if url not in self.outside_cache:
            self.outside_cache[url] = self.is_outside(url)
        return self.outside_cache[url]

    def _from_source(
        self, token: _Token, claim: str, mentions: list, pages: tuple[int, int] | None, sentence: str, unit: _Unit
    ) -> list[_Verdict]:
        """One verdict per figure of the claim, from one source."""
        count = len(mentions)
        if token.kind == "unresolved":
            return [_Verdict("not_checked", "citation_unresolved")] * count
        if self.checks >= MAX_CHECKS:
            return [_Verdict("not_checked", "limit")] * count
        self.checks += 1
        raw: dict[str, Any] = {"text": claim, ("chunk_id" if token.kind == "chunk" else "url"): token.value}
        if pages is not None:
            raw["pages"] = f"{pages[0]}-{pages[1]}"
        item = self.session.check(0, raw)
        if item["status"] == "citation_not_found":
            if token.kind == "chunk":
                return [_Verdict("not_checked", "source_not_held")] * count
            return self._from_other_source(token.value, claim, mentions, sentence, unit)
        numbers = item.get("numbers") or []
        if item["status"] == "invalid":
            return [_Verdict("not_checked", "limit")] * count
        out: list[_Verdict] = []
        for number in numbers[:count]:
            if number["found"] is None:
                out.append(_Verdict("not_checked", "limit"))
            elif not number["found"]:
                out.append(_Verdict("not_found", "not_in_source"))
            elif number.get("match") == "unit_in_context":
                # The digits are there, but "million" or "%" only stands somewhere else in the passage.
                out.append(_Verdict("not_checked", "unit_unclear"))
            elif number.get("context") == "conflicting":
                out.append(_Verdict("conflicting", "context_conflict"))
            else:
                out.append(_Verdict("confirmed", page_mismatch=number.get("page_match") is False))
        return out + [_Verdict("not_checked", "limit")] * (count - len(out))

    def _from_other_source(self, url: str, claim: str, mentions: list, sentence: str, unit: _Unit) -> list[_Verdict]:
        """A source that is not a report: an indicator source, or a page outside Sightline."""
        if self.table is not None and self.table.covers(url):
            countries = self._countries(unit, sentence)
            results = [self.table.match(url, mention, countries, claim) for mention in mentions]
            # The store holds only part of what the source publishes, so a miss proves nothing.
            reasons = {"country_unclear": "country_unclear", "no_match": "no_matching_indicator_value"}
            return [
                _Verdict("confirmed") if result == "confirmed" else _Verdict("not_checked", reasons[result])
                for result in results
            ]
        if self._outside(url):
            return [_Verdict("outside")] * len(mentions)
        return [_Verdict("not_checked", "source_not_held")] * len(mentions)

    def judge(self, unit: _Unit, claim: str, mentions: list, counted: list[int], sentence: str) -> list[_Verdict]:
        """The best verdict for each figure over all sources the unit cites; `counted` are the figures that matter."""
        sources = list(dict.fromkeys((token.kind, token.value) for token in unit.tokens if token.kind != "page"))
        if not sources:
            if _WORD_SOURCE.search(sentence):
                return [_Verdict("not_checked", "citation_unresolved")] * len(mentions)
            return [_Verdict("uncited", "no_citation")] * len(mentions)
        spans = {token.value for token in unit.tokens if token.kind == "page"}
        # With several sources a page cannot be tied to one of them.
        pages = next(iter(spans)) if len(sources) == 1 and len(spans) == 1 else None
        if pages is not None and not verify._valid_span(pages):
            pages = None
        best: list[_Verdict] | None = None
        unread = [_Verdict("not_checked", "limit")] * len(mentions)
        for place, (kind, value) in enumerate(sources):
            stop = place >= MAX_SOURCES or self.checks >= MAX_CHECKS
            found = (
                unread if stop else self._from_source(_Token(0, kind, value), claim, mentions, pages, sentence, unit)
            )
            best = (
                found
                if best is None
                else [min(pair, key=lambda v: VERDICTS.index(v.result)) for pair in zip(best, found, strict=True)]
            )
            if stop or all(best[index].result == "confirmed" for index in counted):
                break
        return best or []


def _counted(claim: str, mentions: list) -> list[int]:
    """Positions of the figures that count something: no day of a date, no "Phase 3", no "No. 12"."""
    labels = _Spans([match.span() for pattern in _LABEL_NUMBERS for match in pattern.finditer(claim)])
    return [index for index, mention in enumerate(mentions) if not labels.holds(mention.start, mention.end)]


def _join_groups(text: str) -> str:
    """ "55 300" with narrow no-break spaces, which are read as one number; the length does not change."""

    def join(match: re.Match) -> str:
        first, rest = match.group(0).split(" ", 1)
        if _LABEL_BEFORE.search(text[max(0, match.start() - 14) : match.start()]):
            return f"{first} " + rest.replace(" ", "\u202f")
        return match.group(0).replace(" ", "\u202f")

    return _SPACED_GROUPS.sub(join, text)


# ── the check ──────────────────────────────────────────────────────────────


def _empty_counts() -> dict[str, int]:
    return {"figures": 0, **dict.fromkeys(VERDICTS, 0), "page_mismatch": 0}


def _short(text: str, limit: int) -> str:
    text = " ".join(sanitize_passage(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def check_figures(
    text: str,
    *,
    sources: dict[str, str] | None,
    is_outside: Callable[[str], bool | None],
    today: dt.date,
) -> dict[str, Any]:
    """Per section of the draft, how many figures were found in the source they cite.

    `sources` and `is_outside` are those of external_draft.check_draft. The six
    verdict counts of a section add up to its `figures`.
    """
    text = str(text or "")
    sections = draft.split_draft(text)
    external = "\n\n".join(section.body for section in draft._top_level(sections, draft._is_external))
    items = draft._read_external(external, today)[1] if external else []
    # A section such as "Human resources" with a numbered list must not decide what [1] cites.
    references = {section.start for section in _reference_sections(sections)}
    listed = [section for section in sections if section.start in references or not draft._is_sources(section)]
    numbered = draft.citation_lookup(listed, sources, items)
    unlisted = _reference_lines(text)

    def lookup(number: str) -> str | None:
        return numbered(number) or unlisted.get(number)

    rows = _rows(sections)
    tokens, masked = _tokens(_blank_spans(text, _hidden_spans(text, sections)), lookup)

    masked = _join_groups(masked)
    work: list[tuple[int, _Unit, str, list, list[int]]] = []
    for order, unit in enumerate(_units(masked, tokens, rows)):
        claim = _SPACES.sub(" ", masked[unit.start : unit.end]).strip()
        mentions = verify.extract_numbers(claim)[0]
        counted = _counted(claim, mentions) if mentions else []
        if counted:
            work.append((order, unit, claim, mentions, counted))
    # The Key Figures are checked first, so a long draft cannot use up the budget before them.
    work.sort(key=lambda entry: (not draft._title_key_figures(rows[entry[1].row].heading), entry[0]))

    counts = [_empty_counts() for _ in rows]
    problems: list[tuple[int, int, dict[str, Any]]] = []
    table = indicator_match.load({token.value for token in tokens if token.kind == "url"})
    with verify.claim_session() as session:
        checker = _Checker(session, table, is_outside, sections, text)
        for order, unit, claim, mentions, counted in work:
            sentence = text[unit.start : unit.end]
            grouped: dict[tuple[str, str], list[str]] = {}
            verdicts = checker.judge(unit, claim, mentions, counted, sentence)
            for mention, verdict in [(mentions[index], verdicts[index]) for index in counted]:
                if verdict.result in ("confirmed", "conflicting", "not_found") and _AMBIGUOUS.fullmatch(mention.raw):
                    verdict = _Verdict("not_checked", "ambiguous_number")
                counts[unit.row]["figures"] += 1
                counts[unit.row][verdict.result] += 1
                counts[unit.row]["page_mismatch"] += verdict.page_mismatch
                if verdict.result in _PROBLEM_ORDER:
                    grouped.setdefault((verdict.result, verdict.reason), []).append(
                        _short(mention.raw, MAX_FIGURE_CHARS)
                    )
            for (result, reason), figures in grouped.items():
                problem = {
                    "section": _short(rows[unit.row].heading, MAX_HEADING_CHARS),
                    "sentence": _short(sentence, MAX_SENTENCE_CHARS),
                    "figures": figures[:MAX_FIGURES_PER_PROBLEM],
                    "result": result,
                    "reason": reason,
                }
                problems.append((_PROBLEM_ORDER.index(result), order, problem))

    totals = _empty_counts()
    for count in counts:
        for key, value in count.items():
            totals[key] += value
    shown = [
        {"section": _short(row.heading, MAX_HEADING_CHARS), **count}
        for row, count in zip(rows, counts, strict=True)
        if count["figures"] or not row.is_title
    ]
    problems.sort(key=lambda entry: entry[:2])
    return {
        "status": "ok",
        "sections": shown[:MAX_SECTIONS],
        "sections_omitted": max(0, len(shown) - MAX_SECTIONS),
        "totals": totals,
        "problems": [problem for _, _, problem in problems[:MAX_PROBLEMS]],
        "problems_omitted": max(0, len(problems) - MAX_PROBLEMS),
        "note": NOTE,
    }
