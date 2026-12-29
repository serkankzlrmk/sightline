"""
sightline_read.external_draft — deterministic form gate for the SITREP section
"Context from outside Sightline".

The gate checks the form of the section, never whether the information is true:
the heading and notice are present, the search status is a known value, every
item names a URL, a publisher and a real past date, and the Key Figures cite no
source from outside Sightline. It makes no network or model call. Parsing is
line based, and no regex nests quantifiers, so the time taken grows linearly
with the length of the input.
"""

from __future__ import annotations

import datetime as dt
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sightline_read.external_context import SECTION_NOTICE, SECTION_TITLE

KEY_FIGURE_TERMS = (
    "key figures",
    "key numbers",
    "temel rakamlar",
    "temel göstergeler",
    "önemli rakamlar",
    "chiffres clés",
    "principaux chiffres",
    "cifras clave",
    "الأرقام الرئيسية",
)
SOURCE_TITLES = (
    "sources",
    "references",
    "kaynaklar",
    "sources et références",
    "fuentes",
    "المصادر",
    "bibliography",
    "kaynakça",
    "bibliographie",
    "bibliografía",
)
MAX_FAILURES_PER_RULE = 10
QUOTE_CHARS = 80
MAX_URL_CHARS_IN_MESSAGE = 120
FUTURE_TOLERANCE = dt.timedelta(days=1)
# Distinct Key Figures URLs looked up in the stores; the rest are reported as unknown.
MAX_KEY_FIGURE_URLS = 200
# A range such as [1-300] expands to at most this many numbers.
MAX_CITATION_RANGE = 50
MAX_UNRESOLVED_LISTED = 10

_NUMBER_PREFIX = re.compile(r"\d{1,3}[.)][ \t]+")
_LIST_MARK = re.compile(r"(?:[-*+]|\d{1,4}[.)])[ \t]+")
_LIST_ITEM = re.compile(r"[ ]{0,3}(?:[-*+]|\d{1,4}[.)])[ \t]+(.*)")
_THEMATIC_BREAK = re.compile(r"(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,}")
_SETEXT_UNDERLINE = re.compile(r"[ ]{0,3}(=+|-+)[ \t]*")
_SEGMENT_SPLIT = re.compile(r"[/()|:\-–—]")
_URL = re.compile(r"(?:https?://|www\.)[^\s<>\[\]()|\"']+", re.IGNORECASE)
_LINKED_MARKER = re.compile(
    r"\[\[(\d{1,4})\]\]\((?:https?://|www\.)[^\s()<>\[\]]+\)|\[(\d{1,4})\]\((?:https?://|www\.)[^\s()<>\[\]]+\)",
    re.IGNORECASE,
)
# [n], [^n], [n,m], [n;m], [n-m], combinations, and a page after the number: [n, p. 4].
_MARKER = re.compile(r"\[[ \t]{0,3}\^?(\d[\d \t,;\-–]*)(?:(?:pp?\.|pages?[ \t])[^\[\]]{0,40})?\]")
_RANGE_SEP = re.compile(r"[-–]")
_SOURCE_ENTRY = re.compile(r"[ ]{0,3}(?:[-*+][ \t]+)?(?:\*\*)?(?:\[(\d{1,4})\]|(\d{1,4})[.)])(?:\*\*)?:?[ \t]+(.*)")
_TABLE_ENTRY = re.compile(r"[ ]{0,3}\|[ \t]*\[?(\d{1,4})\]?[ \t]*\|(.*)")
_DATE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})")
# Month names are bounded and anchored, so a long run of letters or spaces is not rescanned.
_DATE_WORDS = re.compile(
    r"\d{1,2}[ \t]{1,5}[^\W\d_]{1,20}[ \t]{1,5}\d{4}"
    r"|(?<![^\W\d_])[^\W\d_]{1,20}[ \t]{1,5}\d{1,2},?[ \t]{1,5}\d{4}"
)
_DIGIT = re.compile(r"[0-9]")
_FIELD_NAMES = ("publisher", "published", "url")
# Longest known value first; the separators after a value are listed in _SEPARATORS.
_STATUS_PATTERNS = (
    ("searched_no_results", re.compile(r"searched[ \t_-]+no[ \t_-]+results")),
    ("not_searched", re.compile(r"not[ \t_-]+searched")),
    ("searched", re.compile(r"searched")),
)
_SEPARATORS = "(/-–—|"
# The notice may be split over lines and carry emphasis or blockquote marks between words.
_NOTICE = re.compile(
    r"[\s*_>]*".join(re.escape(word) for word in SECTION_NOTICE.split()),
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Section:
    heading: str
    body: str
    start: int
    end: int
    level: int = 2


@dataclass
class _Item:
    text: str
    url: str | None
    markers: list[str]
    publisher: str | None
    date_problem: str | None


def _fold(value: str) -> str:
    """Case fold that maps Turkish dotted capital I to plain I first, so "ÖNEMLİ" matches "önemli"."""
    return unicodedata.normalize("NFC", value).replace("\u0130", "I").casefold()


def _strip_number(text: str) -> str:
    match = _NUMBER_PREFIX.match(text)
    return text[match.end() :] if match else text


def _clean_title(text: str) -> str:
    return _strip_number(text.strip()).rstrip(":").strip()


def _normal_number(text: str) -> str:
    return str(int(text)) if text.isdigit() else text


# ── titles ─────────────────────────────────────────────────────────────────


def _title_external(title: str) -> bool:
    """The title starts with the section title, or has it as a whole segment (split on / ( ) | : - – —)."""
    folded = _fold(title).strip()
    target = _fold(SECTION_TITLE)
    if folded.startswith(target):
        return True
    return any(" ".join(part.split()) == target for part in _SEGMENT_SPLIT.split(folded))


def _title_key_figures(title: str) -> bool:
    folded = _fold(title)
    return any(_fold(term) in folded for term in KEY_FIGURE_TERMS)


def _title_sources(title: str) -> bool:
    folded = _fold(title)
    return any(_fold(term) in folded for term in SOURCE_TITLES)


def _recognised(title: str) -> bool:
    return _title_external(title) or _title_key_figures(title) or _title_sources(title)


# ── line readers ───────────────────────────────────────────────────────────


def _label_line(line: str) -> tuple[str, str] | None:
    """(normalised label, value) of a "Label: value" line; a list marker before it is allowed."""
    if ":" not in line or len(line) - len(line.lstrip(" ")) > 3:
        return None
    text = line.lstrip(" ")
    marked = _LIST_MARK.match(text)
    if marked is not None:
        text = text[marked.end() :]
    label, separator, value = text.partition(":")
    if not separator:
        return None
    return " ".join(label.strip(" \t*_").split()).casefold(), value.strip(" \t*_`.")


def _label_is(label: str, name: str) -> bool:
    """True for the English label alone or with a translation: "Name", "Name / X" or "Name (X)"."""
    return label == name or (label.startswith(name) and label[len(name) :].lstrip()[:1] in ("/", "("))


def _status_line(line: str) -> str | None:
    """The raw value of a "Search status:" line, None for any other line."""
    parts = _label_line(line)
    if parts is None or not _label_is(parts[0], "search status"):
        return None
    return parts[1]


def _field_name(label: str) -> str | None:
    """publisher, published or url for a label such as "Publisher", "Publisher / Yayıncı" or "URL (Bağlantı)"."""
    for name in _FIELD_NAMES:
        if _label_is(label, name):
            return name
    return None


def _atx(line: str) -> tuple[int, str] | None:
    if "#" not in line:
        return None
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3:
        return None
    hashes = len(stripped) - len(stripped.lstrip("#"))
    if not 1 <= hashes <= 6:
        return None
    rest = stripped[hashes:]
    if rest and rest[0] not in " \t":
        return None
    return hashes, _clean_title(rest.strip().rstrip("#").strip())


def _bold(line: str) -> str | None:
    if "**" not in line:
        return None
    text = _strip_number(line.strip())
    if text.endswith(":"):
        text = text[:-1].rstrip()
    if len(text) < 5 or not (text.startswith("**") and text.endswith("**")):
        return None
    inner = text[2:-2]
    if "**" in inner:
        return None
    return _clean_title(inner.strip()) or None


def _fence_run(line: str) -> tuple[str, int, str] | None:
    """(marker character, run length, rest of line) for a line that may open or close a fence."""
    if "`" not in line and "~" not in line:
        return None
    stripped = line.lstrip(" ")
    if len(line) - len(stripped) > 3 or not stripped or stripped[0] not in "`~":
        return None
    char = stripped[0]
    length = len(stripped) - len(stripped.lstrip(char))
    if length < 3:
        return None
    return char, length, stripped[length:]


def _fence_mask(lines: list[str]) -> list[bool]:
    """True for every line inside a CommonMark fence, the fence lines included.

    A fence is closed by a line of the same character, at least as long as its opener,
    with nothing after it. An opener that never closes is ordinary text, so it hides nothing.
    """
    count = len(lines)
    runs = [_fence_run(line) for line in lines]
    # longest closing run for each marker character at or after each index
    closing_below = {char: [0] * (count + 1) for char in "`~"}
    for index in range(count - 1, -1, -1):
        run = runs[index]
        for char in "`~":
            closing = run[1] if run and run[0] == char and not run[2].strip(" \t") else 0
            closing_below[char][index] = max(closing_below[char][index + 1], closing)
    mask = [False] * count
    index = 0
    while index < count:
        run = runs[index]
        if run is None or (run[0] == "`" and "`" in run[2]) or closing_below[run[0]][index + 1] < run[1]:
            index += 1
            continue
        char, length, _ = run
        close = index + 1
        while True:
            candidate = runs[close]
            if (
                candidate is not None
                and candidate[0] == char
                and candidate[1] >= length
                and not candidate[2].strip(" \t")
            ):
                break
            close += 1
        mask[index : close + 1] = [True] * (close - index + 1)
        index = close + 1
    return mask


def _setext(line: str, next_line: str) -> tuple[int, str] | None:
    underline = _SETEXT_UNDERLINE.fullmatch(next_line)
    if underline is None or not line.strip() or _LIST_ITEM.match(line) or _status_line(line) is not None:
        return None
    if _SETEXT_UNDERLINE.fullmatch(line) or _atx(line) or _bold(line):
        return None
    level = 1 if underline.group(1)[0] == "=" else 2
    return level, _clean_title(line.strip())


def _headings(lines: list[str]) -> list[tuple[int, int, int, str, bool]]:
    """(first line, line after the heading, level, title, is_bold) for every heading outside code fences."""
    fenced = _fence_mask(lines)
    found: list[tuple[int, int, int, str, bool]] = []
    index = 0
    while index < len(lines):
        if fenced[index]:
            index += 1
            continue
        line = lines[index]
        atx = _atx(line)
        if atx is not None:
            found.append((index, index + 1, atx[0], atx[1], False))
            index += 1
            continue
        if _status_line(line) is not None:
            index += 1
            continue
        bold = _bold(line)
        if bold is not None:
            found.append((index, index + 1, 2, bold, True))
            index += 1
            continue
        setext = _setext(line, lines[index + 1]) if index + 1 < len(lines) and not fenced[index + 1] else None
        if setext is not None:
            found.append((index, index + 2, setext[0], setext[1], False))
            index += 2
            continue
        index += 1
    return found


def _end_external_h1_at_next_key_figures_or_sources(entries: list[dict[str, Any]]) -> None:
    """An H1 outside-context section ends at the next Key Figures or Sources heading of any level."""
    for index, entry in enumerate(entries):
        if entry["level"] != 1 or not _title_external(entry["title"]):
            continue
        for later in range(index + 1, len(entries)):
            if entries[later]["start"] >= entry["end"]:
                break
            title = entries[later]["title"]
            if _title_key_figures(title) or _title_sources(title):
                entry["end"] = entries[later]["start"]
                break


def split_draft(text: str) -> list[Section]:
    """Every heading of the draft with the section it opens, in document order.

    A section runs to the next heading of the same or a higher level (a smaller
    number); deeper sub-headings stay in its body. Headings inside ``` or ~~~ fences
    are ignored. A bold-only line is a heading only when its title is a recognised
    section title, or when the draft has no # or setext heading besides one
    document title. A line that states the notice is never a heading.
    """
    text = str(text or "")
    lines = text.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    bare = [line.rstrip("\r\n") for line in lines]
    found = _headings(bare)
    markup = [(level, title) for _, _, level, title, bold in found if not bold]
    # One # title above bold section names is still a draft with bold headings.
    has_markup = len(markup) > 1 or any(level > 1 or _recognised(title) for level, title in markup)
    entries = [
        {"start": offsets[first], "body": offsets[after], "level": level, "title": title, "end": len(text)}
        for first, after, level, title, bold in found
        if not _NOTICE.search(title) and (not bold or not has_markup or _recognised(title))
    ]
    open_stack: list[dict[str, Any]] = []
    for entry in entries:
        while open_stack and open_stack[-1]["level"] >= entry["level"]:
            open_stack.pop()["end"] = entry["start"]
        open_stack.append(entry)
    _end_external_h1_at_next_key_figures_or_sources(entries)
    return [
        Section(
            heading=entry["title"],
            body=text[entry["body"] : entry["end"]].strip(),
            start=entry["start"],
            end=entry["end"],
            level=entry["level"],
        )
        for entry in entries
    ]


def _top_level(sections: Iterable[Section], match: Callable[[Section], bool]) -> list[Section]:
    """Matching sections, leaving out any that sit inside another match."""
    chosen: list[Section] = []
    last_end = -1
    for section in sections:
        if section.start < last_end or not match(section):
            continue
        chosen.append(section)
        last_end = section.end
    return chosen


def _is_external(section: Section) -> bool:
    return _title_external(section.heading)


def _is_key_figures(section: Section) -> bool:
    return _title_key_figures(section.heading)


def _is_sources(section: Section) -> bool:
    return _title_sources(section.heading)


# ── citations and URLs ─────────────────────────────────────────────────────


def _clean_url(raw: str) -> str:
    url = raw.rstrip(".,;:!?")
    return "https://" + url if url[:4].lower() == "www." else url


def _urls_in(text: str) -> list[str]:
    return [_clean_url(match.group(0)) for match in _URL.finditer(text)]


def _marker_numbers(text: str) -> list[str]:
    """Citation numbers named by [n], [^n], [n,m], [n-m] (a range expands to at most MAX_CITATION_RANGE)."""
    numbers: list[str] = []
    for match in _MARKER.finditer(text):
        for part in match.group(1).replace(";", ",").split(","):
            bounds = [bound.strip() for bound in _RANGE_SEP.split(part)]
            if len(bounds) > 2 or not all(bound.isdigit() and len(bound) <= 4 for bound in bounds):
                continue
            first = int(bounds[0])
            last = min(int(bounds[-1]), first + MAX_CITATION_RANGE - 1)
            numbers.extend(str(number) for number in range(first, last + 1))
    return numbers


def _source_entry(line: str) -> tuple[str, str] | None:
    """(citation number, text) of a Sources list entry: "1.", "[1]", "[1]:", "- [1]", "**[1]**" or a table row."""
    match = _SOURCE_ENTRY.match(line)
    if match is not None:
        return _normal_number(match.group(1) or match.group(2)), match.group(3)
    table = _TABLE_ENTRY.match(line)
    if table is not None:
        return _normal_number(table.group(1)), table.group(2)
    return None


def _draft_sources(sections: list[Section]) -> dict[str, str]:
    """The first URL of each numbered entry under a Sources/References heading of the draft.

    A URL on a line that follows an entry without one (a continuation line) belongs to that entry.
    The first entry for a number wins.
    """
    found: dict[str, str] = {}
    for section in _top_level(sections, _is_sources):
        pending: str | None = None
        for line in section.body.splitlines():
            entry = _source_entry(line)
            if entry is not None:
                number, text = entry
                urls = _urls_in(text)
                pending = None if urls else number
                if urls:
                    found.setdefault(number, urls[0])
                continue
            if not line.strip():
                pending = None
            elif pending is not None:
                urls = _urls_in(line)
                if urls:
                    found.setdefault(pending, urls[0])
                    pending = None
    return found


def _caller_sources(sources: Any) -> dict[str, str]:
    """The caller's sources by number; a value that is not a web address leaves its number unresolved."""
    out: dict[str, str] = {}
    for key, value in (sources or {}).items():
        if isinstance(value, str) and _URL.match(value.strip()):
            out.setdefault(_normal_number(str(key).strip()), value.strip())
    return out


def _first_url(numbers: list[str], lookup: Callable[[str], str | None]) -> str | None:
    for number in numbers:
        url = lookup(number)
        if url:
            return url
    return None


def _key_figure_urls(body: str, lookup: Callable[[str], str | None]) -> tuple[list[str], list[str]]:
    """(distinct URLs, citation numbers with no URL) for the Key Figures text.

    An inline link next to a marker, [[n]](url) or [n](url), is the URL of that marker.
    Other markers resolve through `lookup`. Bare URLs count as written; www. addresses as https.
    """
    urls: dict[str, None] = dict.fromkeys(_urls_in(body))
    missing: dict[str, None] = {}
    for number in _marker_numbers(_LINKED_MARKER.sub(" ", body)):
        url = lookup(number)
        if url:
            urls[url] = None
        else:
            missing[number] = None
    return list(urls), list(missing)


# ── external section ───────────────────────────────────────────────────────


def _status_value(raw: str) -> str | None:
    """A known status, optionally followed by a separator and a note ("searched (2 reports)")."""
    value = raw.strip(" \t*_`").casefold()
    for key, pattern in _STATUS_PATTERNS:
        match = pattern.match(value)
        if match is None:
            continue
        rest = value[match.end() :].lstrip(" \t")
        if not rest.strip(" \t.;!?`*_") or rest[0] in _SEPARATORS:
            return key
    return None


def _fields(raw: str) -> dict[str, str]:
    fields: dict[str, str] = {}
    for segment in re.split(r"[|\n]", raw):
        parts = _label_line(segment.strip())
        if parts is None:
            continue
        name = _field_name(parts[0])
        if name is not None:
            fields.setdefault(name, parts[1])
    return fields


def _has_figure(text: str) -> bool:
    """A digit that is not part of a date."""
    return _DIGIT.search(_DATE_WORDS.sub(" ", _DATE.sub(" ", text))) is not None


def _date_problem(raw: str | None, today: dt.date) -> str | None:
    value = (raw or "").strip(" \t`*_.")
    if not value:
        return "missing"
    match = _DATE.fullmatch(value)
    if match is None:
        return "invalid"
    try:
        day = dt.date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return "invalid"
    if day > today + FUTURE_TOLERANCE:
        return "future"
    return None


def _item(raw: str, markers: list[str], fields: dict[str, str], today: dt.date) -> _Item:
    urls = _urls_in(raw)
    return _Item(
        text=" ".join(raw.split()),
        url=urls[0] if urls else None,
        markers=markers,
        publisher=fields.get("publisher") or None,
        date_problem=_date_problem(fields.get("published"), today),
    )


def _read_external(body: str, today: dt.date) -> tuple[str | None, list[_Item]]:
    """(search status or None, items) for the text of the external section(s).

    A block is a run of lines between breaks (blank lines, headings, rules and the status
    line). Bold-only lines never break a block and never start one. A block counts as an
    item when it has a URL, a [n] marker or a Publisher/Published label; under status
    "searched" it also counts when it is a list item or a paragraph with a figure that is
    not a date.
    """
    body = _NOTICE.sub(" ", body)
    status: str | None = None
    status_seen = False
    # Each block is [is_list, lines]; None marks a break.
    blocks: list[list[Any] | None] = []
    for line in body.splitlines():
        status_raw = _status_line(line)
        if status_raw is not None:
            if not status_seen:
                status_seen = True
                status = _status_value(status_raw)
            blocks.append(None)
            continue
        if not line.strip() or _atx(line) is not None or _THEMATIC_BREAK.fullmatch(line.strip()):
            blocks.append(None)
            continue
        list_match = _LIST_ITEM.match(line)
        if list_match is not None:
            blocks.append([True, [list_match.group(1)]])
        elif blocks and blocks[-1] is not None:
            blocks[-1][1].append(line.strip())
        elif _bold(line) is None:
            blocks.append([False, [line.strip()]])

    items: list[_Item] = []
    for block in blocks:
        if block is None:
            continue
        is_list, lines = block
        raw = "\n".join(lines)
        markers = _marker_numbers(raw)
        fields = _fields(raw)
        searched = status == "searched"
        if not (_urls_in(raw) or markers or fields or (searched and (is_list or _has_figure(raw)))):
            continue
        items.append(_item(raw, markers, fields, today))
    return status, items


# ── gate ───────────────────────────────────────────────────────────────────


def _quote(text: str) -> str:
    return text[:QUOTE_CHARS]


def _fail(rule: str, message: str) -> dict[str, str]:
    return {"rule": rule, "message": message}


def _cap(failures: list[dict[str, str]], rule: str, messages: list[str]) -> None:
    for message in messages[:MAX_FAILURES_PER_RULE]:
        failures.append(_fail(rule, message))
    extra = len(messages) - MAX_FAILURES_PER_RULE
    if extra > 0:
        failures.append(_fail(rule, f"{extra} more item(s) with the same problem not listed."))


def citation_lookup(
    sections: list[Section], sources: dict[str, str] | None, items: list[_Item]
) -> Callable[[str], str | None]:
    """The [n] resolver for a draft: the draft's Sources list, then the external items, then `sources`."""
    draft_sources = _draft_sources(sections)
    caller = _caller_sources(sources)
    defined: dict[str, str] = {}
    for item in items:
        if item.url:
            for number in item.markers:
                defined.setdefault(number, item.url)

    def lookup(number: str) -> str | None:
        for mapping in (draft_sources, defined, caller):
            url = mapping.get(number)
            if url:
                return url
        return None

    return lookup


def check_draft(
    text: str,
    *,
    sources: dict[str, str] | None,
    is_outside: Callable[[str], bool | None],
    today: dt.date,
) -> dict[str, Any]:
    """Form check of the external-context section and the Key Figures of a SITREP draft.

    `sources` maps citation numbers to URLs supplied by the caller: item n of the list is [n].
    A [n] in the Key Figures resolves in this order:
    1. an inline link next to the marker, [[n]](url) or [n](url), which decides that marker by itself;
    2. the draft's own Sources list;
    3. the URL of an item in the external section that cites [n];
    4. `sources`, which only fills numbers the draft does not define.
    `is_outside(url)` returns True for a source outside Sightline, False for one inside, None when unknown.
    """
    sections = split_draft(text)
    failures: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []

    status: str | None = None
    items: list[_Item] = []
    external = _top_level(sections, _is_external)
    if not external:
        failures.append(
            _fail(
                "section_missing",
                f'No "{SECTION_TITLE}" section. Add it even when nothing was searched: '
                'a "not_searched" section with the notice passes.',
            )
        )
    else:
        body = "\n\n".join(section.body for section in external)
        if _NOTICE.search(body) is None:
            failures.append(_fail("notice_missing", f'The section must contain the notice: "{SECTION_NOTICE}"'))
        status, items = _read_external(body, today)

    lookup = citation_lookup(sections, sources, items)

    if external:
        if status is None:
            failures.append(
                _fail(
                    "status_missing",
                    'The section needs one line "Search status: searched", "searched_no_results" or '
                    '"not_searched" (a missing or unknown value counts as missing).',
                )
            )
        if status == "searched" and not items:
            failures.append(
                _fail(
                    "status_conflict",
                    'Search status is "searched" but the section lists no items. '
                    "In a draft without ## headings, a bold line on its own ends the section.",
                )
            )
        elif status in ("searched_no_results", "not_searched") and items:
            failures.append(
                _fail(
                    "status_conflict",
                    f'The section lists {len(items)} item(s) but the search status is "{status}".',
                )
            )
        for item in items:
            if item.url is None:
                item.url = _first_url(item.markers, lookup)
        _cap(
            failures,
            "item_missing_url",
            [
                f'Item "{_quote(item.text)}" has no URL: add a link, or a [n] listed under Sources.'
                for item in items
                if not item.url
            ],
        )
        _cap(
            failures,
            "item_missing_publisher",
            [f'Item "{_quote(item.text)}" has no Publisher.' for item in items if not item.publisher],
        )
        date_messages = {
            "missing": "has no Published date (YYYY-MM-DD)",
            "invalid": "has an invalid Published date (use a real date as YYYY-MM-DD)",
            "future": "has a Published date after today",
        }
        _cap(
            failures,
            "item_missing_date",
            [f'Item "{_quote(item.text)}" {date_messages[item.date_problem]}.' for item in items if item.date_problem],
        )

    key_figures = _top_level(sections, _is_key_figures)
    key_figures_checked = any(section.body for section in key_figures)
    if not key_figures_checked:
        warnings.append(
            _fail(
                "key_figures_not_found", "No Key Figures section with content found, so no figure source was checked."
            )
        )
    else:
        body = "\n\n".join(section.body for section in key_figures)
        urls, missing = _key_figure_urls(body, lookup)
        checked = urls[:MAX_KEY_FIGURE_URLS]
        skipped = len(urls) - len(checked)
        outside: list[str] = []
        unknown: list[str] = []
        for url in checked:
            verdict = is_outside(url)
            if verdict is True:
                outside.append(url)
            elif verdict is None:
                unknown.append(url)
        if outside:
            shown = "; ".join(url[:MAX_URL_CHARS_IN_MESSAGE] for url in outside[:3])
            failures.append(
                _fail(
                    "external_in_key_figures",
                    f"Key Figures cite {len(outside)} source(s) from outside Sightline ({shown}). "
                    "Move that information into the outside-context section. "
                    "Cite the exact URL the Sightline tool returned.",
                )
            )
        if unknown or skipped:
            message = (
                f"{len(unknown) + skipped} URL(s) in Key Figures could not be checked against the corpus "
                "or the indicator store."
            )
            if skipped:
                message += f" The first {MAX_KEY_FIGURE_URLS} distinct URLs were checked; {skipped} were not."
            warnings.append(_fail("source_unknown", message))
        if missing:
            listed = ", ".join(f"[{number}]" for number in missing[:MAX_UNRESOLVED_LISTED])
            more = len(missing) - MAX_UNRESOLVED_LISTED
            if more > 0:
                listed += f" and {more} more"
            warnings.append(
                _fail(
                    "citation_unresolved",
                    f"Key Figures cite {listed} with no URL in the Sources list, the outside-context items "
                    "or sources_json.",
                )
            )

    return {
        "passed": not failures,
        "status": status,
        "items": len(items),
        "failures": failures,
        "warnings": warnings,
        "key_figures_checked": key_figures_checked,
    }


def strip_external(text: str) -> str:
    """The draft without its outside-context section(s)."""
    text = str(text or "")
    spans = [(section.start, section.end) for section in _top_level(split_draft(text), _is_external)]
    if not spans:
        return text
    pieces: list[str] = []
    position = 0
    for start, end in spans:
        pieces.append(text[position:start])
        position = end
    pieces.append(text[position:])
    return "".join(pieces)
