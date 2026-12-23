"""
sightline_read.claim_context — does the wording around a found figure agree with the claim?

Pure functions, no database and no network. verify.py uses this to check, for each
figure a claim cites and each passage where that figure was found, whether the
words next to the figure in the source name the same group, sex, quarter or year as
the claim. The check is lexical and uses a short curated list of qualifiers, so it
is a signal for a reader, not a judgement of meaning.

Layouts are read from the text as the source stores it: pipe tables keep their
cells, PDF text usually does not (columns come out as runs of spaces), so the
layouts a pipe-free table can take are read as well.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from sightline_read import corpus

CONTEXT_STATUSES = ("consistent", "weak", "conflicting", "unverified")
BASES = ("table_cell", "table_column", "table_aligned", "table_row", "label_above", "segment", "sentence")
# Layouts where a year or quarter next to the figure is the figure's own column or cell.
# In running text a different year elsewhere in the sentence is usually another figure's period.
PERIOD_FIRM_BASES = frozenset({"table_cell", "table_column", "table_aligned"})
PERIOD_GROUPS = frozenset({"year", "quarter"})
CONTEXT_CHARS = 160
MAX_LINE_CHARS = 400
HEADER_LOOKBACK_LINES = 12
MAX_CONTEXT_TERMS = 12
CONSISTENT_MIN_OVERLAP = 0.5
GROUP_MATCH_MIN_OVERLAP = 0.34
ENGLISH_MIN_SHARE = 0.15
# Groups where several members near one figure mean the figure's group is unknown.
# Years and quarters are not capped: a period range next to a figure is common.
CAPPED_GROUPS = frozenset({"population", "sex_age"})
# Extra words that never name a group, period or row (folded forms, see fold()).
STOPWORDS_EXTRA = frozenset(
    """
    million thousand billion percent per cent pct yuzde milyon milyar bin people person persons
    individuals estimated approximately around nearly almost about total reported according
    """.split()
)
_TERM_STOPWORDS = corpus.STOPWORDS | STOPWORDS_EXTRA
# A specific member and its generic parent: the figure may name either, so it is related, not conflicting.
PARENT_MEMBER = {"refugee returnees": "refugees", "IDP returnees": "IDPs"}
# Folded Turkish endings a one-word Turkish alias may take (plural, case, possessive). Any other
# ending means a different word ("kizilay", "kizamik" are not "kiz" + ending).
_TURKISH_SUFFIXES = frozenset(
    """
    lar ler larin lerin lari leri lara lere larda lerde lardan lerden
    in un nin nun i u si su a e ya ye da de ta te dan den tan ten yi yu ni nu
    """.split()
)
# Alias words join across spaces or a hyphen, or across one line break (a wrapped PDF line).
# Anything else in between (a figure, a "|" cell, a blank line) keeps them apart.
_JOIN = re.compile(r"[ -]+|[ -]*\n[ -]*")

# (group, canonical member, aliases). English aliases match stemmed words; aliases
# starting with "~" are Turkish and match folded words by prefix.
_LEXICON: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("population", "refugee returnees", ("refugee returnee", "returned refugee", "~geri donen multeci")),
    ("population", "IDP returnees", ("idp returnee", "returned idp", "~geri donen yerinden edilmis")),
    (
        "population",
        "host community",
        ("host community", "hosting community", "host population", "non displaced", "~ev sahibi topluluk"),
    ),
    ("population", "IDPs", ("idp", "internally displaced", "~ulke icinde yerinden edilmis")),
    ("population", "refugees", ("refugee", "~multeci")),
    ("population", "asylum seekers", ("asylum seeker", "~siginmaci")),
    ("sex_age", "women", ("woman", "women", "~kadin")),
    ("sex_age", "men", ("men", "~erkek")),
    ("sex_age", "girls", ("girl", "~kiz")),
    ("sex_age", "boys", ("boy", "~erkek cocuk", "~oglan")),
)

_WORD = re.compile(r"[^\W\d_]+")
_YEAR = re.compile(r"(?<![\d,.])(19\d{2}|20\d{2})(?!\d)")
_QUARTER = re.compile(
    r"\bq\s?(?P<q>[1-4])\b|\b(?P<w>first|second|third|fourth)\s+quarter\b|\b(?P<t>[1-4])\.?\s*[çc]eyrek\b",
    re.IGNORECASE,
)
_QUARTER_WORDS = {"first": "1", "second": "2", "third": "3", "fourth": "4"}
_SENTENCE_END = re.compile(r"[.!?](?=\s|\Z)|\n\s*\n")
_STEM_SKIP = 3


@dataclass(frozen=True)
class ClaimSide:
    """What a claim says about one of its figures: (surface, stem) terms and (group, member) qualifiers."""

    terms: tuple[tuple[str, str], ...]
    qualifiers: tuple[tuple[str, str], ...]
    english_like: bool


@dataclass(frozen=True)
class PassageSide:
    """What the source says next to one found figure: layout basis, (group, members) and word stems.

    period_split is True when the figure's segment has its own year or quarter, and
    at least one other figure in the same segment has one too. members_complete is
    False when the members may be only part of what the layout names (a table header
    that was read from several lines), so a claim member missing here is not a conflict.
    """

    basis: str
    members: tuple[tuple[str, frozenset], ...]
    stems: frozenset
    period_split: bool = False
    members_complete: bool = True


@dataclass(frozen=True)
class ContextResult:
    status: str
    basis: str
    terms_found: tuple[str, ...]
    terms_missing: tuple[str, ...]
    conflicts: tuple[tuple[str, str], ...]
    reason: str


@dataclass(frozen=True)
class _Token:
    start: int
    end: int
    surface: str
    folded: str
    stem: str


@dataclass(frozen=True)
class _Qual:
    start: int
    end: int
    group: str
    member: str


@dataclass(frozen=True)
class _Alias:
    group: str
    member: str
    tokens: tuple[str, ...]
    prefix: bool


@dataclass(frozen=True)
class PassageText:
    """A passage prepared once: figures blanked, lines, words and qualifiers with their offsets."""

    masked: str
    spans: tuple[tuple[int, int], ...]
    span_starts: tuple[int, ...]
    lines: tuple[tuple[int, int], ...]
    line_starts: tuple[int, ...]
    tokens: tuple[_Token, ...]
    token_starts: tuple[int, ...]
    quals: tuple[_Qual, ...]
    qual_starts: tuple[int, ...]


def fold(text: str) -> str:
    """Casefolded text without diacritics (Turkish dotless i included), for matching."""
    decomposed = unicodedata.normalize("NFKD", text.casefold().replace("ı", "i"))
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def stem(word: str) -> str:
    """A light English stemmer, applied to both sides of every comparison.

    It only has to make "returnees", "returnee" and "returned" agree, so it stops
    early: short words, double s, -us and -is endings are kept as they are.
    """
    if len(word) <= _STEM_SKIP:
        return word
    if word.endswith("ies"):
        word = word[:-3] + "y"
    elif word.endswith("sses"):
        word = word[:-2]
    elif word.endswith("s") and not word.endswith(("ss", "us", "is")):
        word = word[:-1]
    if word.endswith("ing") and len(word) > 5:
        word = word[:-3]
    if word.endswith("ed") and len(word) > 4:
        word = word[:-2]
    if word.endswith("y") and len(word) > _STEM_SKIP:
        word = word[:-1] + "i"
    return word


def _aliases() -> tuple[_Alias, ...]:
    out: list[_Alias] = []
    for group, member, aliases in _LEXICON:
        for alias in aliases:
            if alias.startswith("~"):
                out.append(_Alias(group, member, tuple(fold(alias[1:]).split()), prefix=True))
            else:
                out.append(_Alias(group, member, tuple(stem(fold(w)) for w in alias.split()), prefix=False))
    # Longest alias first, so "IDP returnees" is never read as "IDPs".
    out.sort(key=lambda a: (-len(a.tokens), -len(" ".join(a.tokens))))
    return tuple(out)


_ALIASES = _aliases()


# Common words that would hide real conflicts if they counted as a split group name.
_GENERIC_SPLIT_WORDS = frozenset({"host", "population", "non", "ev", "cocuk"})


def _split_words() -> dict[tuple[str, str], frozenset[str]]:
    """Per (group, member), the distinctive words of its multi-word aliases that no other member uses."""
    owners: dict[tuple[str, str], set[str]] = {}
    for alias in _ALIASES:
        for word in alias.tokens:
            owners.setdefault((alias.group, word), set()).add(alias.member)
    out: dict[tuple[str, str], set[str]] = {}
    for alias in _ALIASES:
        if len(alias.tokens) < 2:
            continue
        for word in alias.tokens:
            if (
                owners[(alias.group, word)] == {alias.member}
                and word not in corpus.STOPWORDS
                and word not in _GENERIC_SPLIT_WORDS
            ):
                out.setdefault((alias.group, alias.member), set()).add(word)
    return {key: frozenset(words) for key, words in out.items()}


_SPLIT_WORDS = _split_words()


def _blank(text: str, spans) -> str:
    """The text with each (start, end) span replaced by spaces (length kept)."""
    parts: list[str] = []
    pos = 0
    for start, end in spans:
        parts.append(text[pos:start])
        parts.append(" " * (end - start))
        pos = end
    parts.append(text[pos:])
    return "".join(parts)


def _tokens(masked: str) -> list[_Token]:
    out = []
    for match in _WORD.finditer(masked):
        if match.start() > 0 and masked[match.start() - 1] in "'\u2019":
            # A suffix after an apostrophe ("%8'i", "Sudan's") belongs to the word before it.
            continue
        surface = match.group(0)
        folded = fold(surface)
        out.append(_Token(match.start(), match.end(), surface.casefold(), folded, stem(folded)))
    return out


def _alias_at(text: str, tokens: list[_Token], i: int, alias: _Alias) -> bool:
    """Whether the alias starts at token i. Its words must be joined by spaces or a hyphen only."""
    if i + len(alias.tokens) > len(tokens):
        return False
    for j, want in enumerate(alias.tokens):
        token = tokens[i + j]
        if j and _JOIN.fullmatch(text, tokens[i + j - 1].end, token.start) is None:
            return False
        if alias.prefix:
            if not token.folded.startswith(want):
                return False
            suffix = token.folded[len(want) :]
            if len(alias.tokens) == 1 and suffix and suffix not in _TURKISH_SUFFIXES:
                return False
        elif token.stem != want:
            return False
    return True


def _analyse(text: str, masked: str) -> tuple[list[_Token], list[_Qual]]:
    """Words of the text (figures blanked) and the qualifiers they name, in order.

    Years and quarters are read from the unblanked text, because "3. çeyrek" has a
    figure in it that the claim still means as a quarter.
    """
    tokens = _tokens(masked)
    quals: list[_Qual] = []
    i = 0
    while i < len(tokens):
        for alias in _ALIASES:
            if _alias_at(text, tokens, i, alias):
                last = tokens[i + len(alias.tokens) - 1]
                quals.append(_Qual(tokens[i].start, last.end, alias.group, alias.member))
                i += len(alias.tokens)
                break
        else:
            i += 1
    for match in _YEAR.finditer(text):
        quals.append(_Qual(match.start(), match.end(), "year", match.group(1)))
    for match in _QUARTER.finditer(text):
        if match.group("q"):
            digit = match.group("q")
        elif match.group("w"):
            digit = _QUARTER_WORDS[match.group("w").lower()]
        else:
            digit = match.group("t")
        quals.append(_Qual(match.start(), match.end(), "quarter", f"Q{digit}"))
    quals.sort(key=lambda q: q.start)
    return tokens, quals


def _english_like(tokens: list[_Token]) -> bool:
    if not tokens:
        return False
    stops = sum(1 for token in tokens if token.folded in corpus.STOPWORDS)
    return stops >= 1 and stops / len(tokens) >= ENGLISH_MIN_SHARE


def _claim_terms(tokens: list[_Token], quals: list[_Qual]) -> tuple[tuple[str, str], ...]:
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for token in tokens:
        if len(token.folded) < 2 or token.folded in _TERM_STOPWORDS:
            continue
        if any(q.start <= token.start < q.end for q in quals):
            continue
        if token.stem in seen:
            continue
        seen.add(token.stem)
        out.append((token.surface, token.stem))
        if len(out) == MAX_CONTEXT_TERMS:
            break
    return tuple(out)


def _groups_or_none(segments: list[list[_Qual]]) -> list[set] | None:
    """One set of (group, member) per segment; None if a segment has no member or two of one group."""
    out: list[set] = []
    for segment in segments:
        if not segment:
            return None
        chosen: dict[str, str] = {}
        for qual in segment:
            if chosen.setdefault(qual.group, qual.member) != qual.member:
                return None
        out.append(set(chosen.items()))
    return out


def _shared_groups(sets: list[set]) -> list[set]:
    """Keep only the groups that every segment names: a group named by one segment alone is not split."""
    shared = set.intersection(*({group for group, _ in segment} for segment in sets))
    return [{pair for pair in segment if pair[0] in shared} for segment in sets]


def _segment_sets(
    quals: list[_Qual], qual_starts: list[int], figures: list[tuple[int, int]], lo: int, hi: int
) -> list[set] | None:
    """Members of the qualifier segment that belongs to each figure, or None when segmenting fails.

    A single figure is never segmented: its words are the whole window, so a label
    before it (or a label after it) cannot decide its group. For two or more figures,
    each figure first takes the words from the previous figure up to itself, and then
    the words from itself up to the next figure. A segment must hold a member, and no
    group may have two members in it. If both readings succeed and give a figure
    different members, the figure gets the union (ambiguous). If only one reading
    succeeds, only the groups every segment names are kept.
    """
    if len(figures) < 2:
        return None

    def between(a: int, b: int) -> list[_Qual]:
        return quals[bisect_left(qual_starts, a) : bisect_left(qual_starts, b)]

    before = []
    prev = lo
    for _, end in figures:
        before.append(between(prev, end))
        prev = end
    before_sets = _groups_or_none(before)
    after = []
    for k, (start, _) in enumerate(figures):
        nxt = figures[k + 1][0] if k + 1 < len(figures) else hi
        after.append(between(start, nxt))
    after_sets = _groups_or_none(after)
    if before_sets is None and after_sets is None:
        return None
    if before_sets is None:
        return _shared_groups(after_sets)
    if after_sets is None:
        return _shared_groups(before_sets)
    return [b if b == a else b | a for b, a in zip(before_sets, after_sets, strict=True)]


def _period_split(sets: list[set] | None) -> bool:
    """Whether at least two figures of a segmented run have their own year or quarter."""
    if sets is None:
        return False
    return sum(1 for segment in sets if any(group in PERIOD_GROUPS for group, _ in segment)) >= 2


def segment_members(text: str, figure_spans: list[tuple[int, int]]) -> list[set] | None:
    """(group, member) sets per figure in the text, or None if the text cannot be segmented."""
    spans = sorted(figure_spans)
    _, quals = _analyse(text, _blank(text, spans))
    return _segment_sets(quals, [q.start for q in quals], spans, 0, len(text))


def _one_member_per_group(pairs: set) -> tuple[tuple[str, str], ...]:
    """The (group, member) pairs whose group names exactly one member; a claim figure with two is ambiguous."""
    groups = [group for group, _ in pairs]
    return tuple(sorted(pair for pair in pairs if groups.count(pair[0]) == 1))


def _single_members(quals: list[_Qual]) -> tuple[tuple[str, str], ...]:
    """Qualifiers of a claim whose group names exactly one member anywhere in the claim."""
    seen: dict[str, set[str]] = {}
    for qual in quals:
        seen.setdefault(qual.group, set()).add(qual.member)
    return tuple(sorted((group, next(iter(members))) for group, members in seen.items() if len(members) == 1))


def claim_sides(text: str, figure_spans: list[tuple[int, int]]) -> list[ClaimSide]:
    """One ClaimSide per figure of the claim, in order. The text has URLs and dates already blanked."""
    spans = sorted(figure_spans)
    tokens, quals = _analyse(text, _blank(text, spans))
    english = _english_like(tokens)
    terms = _claim_terms(tokens, quals)
    sets = _segment_sets(quals, [q.start for q in quals], spans, 0, len(text))
    if sets is not None:
        per_figure = [_one_member_per_group(members) for members in sets]
    else:
        whole = _single_members(quals)
        per_figure = [whole for _ in spans]
    return [ClaimSide(terms=terms, qualifiers=qualifiers, english_like=english) for qualifiers in per_figure]


def label_members(text: str) -> tuple[tuple[str, frozenset], ...]:
    """The (group, members) that a row label or column header names."""
    groups: dict[str, set[str]] = {}
    for qual in _analyse(text, text)[1]:
        groups.setdefault(qual.group, set()).add(qual.member)
    return tuple(sorted((group, frozenset(names)) for group, names in groups.items()))


def passage_text(text: str, figure_spans: list[tuple[int, int]]) -> PassageText:
    """Prepare a passage once: its figures are blanked and its lines, words and qualifiers located."""
    spans = sorted(figure_spans)
    masked = _blank(text, spans)
    tokens, quals = _analyse(text, masked)
    lines: list[tuple[int, int]] = []
    start = 0
    for line in masked.split("\n"):
        lines.append((start, start + len(line)))
        start += len(line) + 1
    return PassageText(
        masked=masked,
        spans=tuple(spans),
        span_starts=tuple(s for s, _ in spans),
        lines=tuple(lines),
        line_starts=tuple(a for a, _ in lines),
        tokens=tuple(tokens),
        token_starts=tuple(t.start for t in tokens),
        quals=tuple(quals),
        qual_starts=tuple(q.start for q in quals),
    )


def _span_indexes(p: PassageText, lo: int, hi: int) -> list[int]:
    """Figures of the passage that start inside [lo, hi)."""
    return list(range(bisect_left(p.span_starts, lo), bisect_left(p.span_starts, hi)))


def _quals_between(p: PassageText, lo: int, hi: int) -> list[_Qual]:
    return list(p.quals[bisect_left(p.qual_starts, lo) : bisect_left(p.qual_starts, hi)])


def _side(
    p: PassageText,
    basis: str,
    ranges: list[tuple[int, int]],
    members,
    period_split: bool = False,
    members_complete: bool = True,
) -> PassageSide:
    groups: dict[str, set[str]] = {}
    for group, member in members:
        groups.setdefault(group, set()).add(member)
    tokens = [
        token
        for lo, hi in ranges
        for token in p.tokens[bisect_left(p.token_starts, lo) : bisect_left(p.token_starts, hi)]
    ]
    return PassageSide(
        basis=basis,
        members=tuple(sorted((group, frozenset(names)) for group, names in groups.items())),
        stems=frozenset(token.stem for token in tokens),
        period_split=period_split,
        members_complete=members_complete,
    )


def _cells(masked: str, lo: int, hi: int) -> list[tuple[int, int]]:
    """Absolute (start, end) of each '|' cell of the line [lo, hi)."""
    cells = []
    pos = lo
    for part in masked[lo:hi].split("|"):
        cells.append((pos, pos + len(part)))
        pos += len(part) + 1
    return cells


def _has_words(masked: str, lo: int, hi: int) -> bool:
    return _WORD.search(masked[lo:hi]) is not None


def _header_line(p: PassageText, first: int) -> tuple[int, list[_Qual]] | None:
    """The nearest earlier line (within the lookback) with words and no figures, and its qualifiers."""
    for j in range(first - 1, max(-1, first - 1 - HEADER_LOOKBACK_LINES), -1):
        lo, hi = p.lines[j]
        if _span_indexes(p, lo, hi) or not _has_words(p.masked, lo, hi):
            continue
        return j, _quals_between(p, lo, hi)
    return None


def _table_side(p: PassageText, index: int, li: int, cells: list[tuple[int, int]]) -> PassageSide:
    fs = p.spans[index][0]
    c = next(k for k, (a, b) in enumerate(cells) if a <= fs < b)
    a, b = cells[c]
    if _has_words(p.masked, a, b):
        ranges = [(a, b)] if c == 0 else [cells[0], (a, b)]
        return _side(p, "table_cell", ranges, [(q.group, q.member) for q in _quals_between(p, a, b)])
    for j in range(li - 1, max(-1, li - 1 - HEADER_LOOKBACK_LINES), -1):
        lo, hi = p.lines[j]
        if _span_indexes(p, lo, hi) or "|" not in p.masked[lo:hi] or not _has_words(p.masked, lo, hi):
            continue
        header_cells = _cells(p.masked, lo, hi)
        if len(header_cells) != len(cells):
            continue
        ha, hb = header_cells[c]
        ranges = [cells[0], (ha, hb)]
        return _side(p, "table_column", ranges, [(q.group, q.member) for q in _quals_between(p, ha, hb)])
    line_lo, line_hi = p.lines[li]
    line_members = [(q.group, q.member) for q in _quals_between(p, line_lo, line_hi)]
    ranges = [cells[0], (a, b)] if c else [(a, b)]
    return _side(p, "table_row", ranges, line_members)


def _bare_run(p: PassageText, li: int) -> tuple[int, list[int]]:
    """The consecutive lines around li that hold figures and no words, and the figures in them."""

    def bare(j: int) -> bool:
        lo, hi = p.lines[j]
        return bool(_span_indexes(p, lo, hi)) and not _has_words(p.masked, lo, hi)

    first = li
    while first - 1 >= 0 and bare(first - 1):
        first -= 1
    last = li
    while last + 1 < len(p.lines) and bare(last + 1):
        last += 1
    lo, hi = p.lines[first][0], p.lines[last][1]
    return first, _span_indexes(p, lo, hi)


def _value_line_side(p: PassageText, index: int, li: int, bare: bool) -> PassageSide:
    ls, le = p.lines[li]
    if bare:
        first, run = _bare_run(p, li)
    else:
        first, run = li, _span_indexes(p, ls, le)
    header = _header_line(p, first)
    if header is not None and len(header[1]) == len(run):
        qual = header[1][run.index(index)]
        ranges: list[tuple[int, int]] = []
        if not bare:
            label_end = p.spans[run[0]][0]
            if _has_words(p.masked, ls, label_end):
                ranges.append((ls, label_end))
        ranges.append((qual.start, qual.end))
        return _side(p, "table_aligned", ranges, [(qual.group, qual.member)])
    if bare:
        for j in range(first - 1, max(-1, first - 1 - HEADER_LOOKBACK_LINES), -1):
            lo, hi = p.lines[j]
            if _has_words(p.masked, lo, hi):
                return _side(p, "label_above", [(lo, hi)], [(q.group, q.member) for q in _quals_between(p, lo, hi)])
        return _side(p, "label_above", [], [])
    # A prose line can start or end mid-sentence (PDF line wraps), so its first or last
    # figure would take the label of a neighbour: the whole sentence decides first.
    lo, hi, figures, sentence_sets = _sentence_window(p, index)
    if sentence_sets is not None and all(i in figures for i in run):
        return _side(p, "segment", [(lo, hi)], sentence_sets[figures.index(index)], _period_split(sentence_sets))
    spans = [p.spans[i] for i in run]
    sets = _segment_sets(list(p.quals), list(p.qual_starts), spans, ls, le)
    if sets is not None:
        return _side(p, "segment", [(ls, le)], sets[run.index(index)], _period_split(sets))
    if header is not None:
        # A header can wrap onto several lines, so every word-only line above is read; more
        # named groups only make the row weaker, never a conflict.
        members = [(q.group, q.member) for q in _quals_between(p, ls, le)]
        for j in range(first - 1, max(-1, first - 1 - HEADER_LOOKBACK_LINES), -1):
            lo, hi = p.lines[j]
            if _span_indexes(p, lo, hi) or not _has_words(p.masked, lo, hi):
                continue
            members += [(q.group, q.member) for q in _quals_between(p, lo, hi)]
        return _side(p, "table_row", [(ls, le)], members, members_complete=False)
    return _sentence_side(p, index)


def _sentence_window(p: PassageText, index: int) -> tuple[int, int, list[int], list[set] | None]:
    """The sentence around the figure: its bounds, its figures and their segment members (or None)."""
    fs, fe = p.spans[index]
    lo = max(0, fs - CONTEXT_CHARS)
    hi = min(len(p.masked), fe + CONTEXT_CHARS)
    before = list(_SENTENCE_END.finditer(p.masked, lo, fs))
    if before:
        lo = before[-1].end()
    end_match = _SENTENCE_END.search(p.masked, fe, hi)
    if end_match is not None:
        hi = end_match.start()
    figures = _span_indexes(p, lo, hi)
    sets = _segment_sets(list(p.quals), list(p.qual_starts), [p.spans[i] for i in figures], lo, hi)
    if sets is None:
        # A leading unlabelled number (a heading such as "1.2 Freedom of Movement") has no
        # group before or after it; segment the figures that follow it without it.
        while len(figures) > 2 and not _quals_between(p, lo, p.spans[figures[1]][0]):
            lo = p.spans[figures[0]][1]
            figures = figures[1:]
        sets = _segment_sets(list(p.quals), list(p.qual_starts), [p.spans[i] for i in figures], lo, hi)
        if sets is not None and index not in figures:
            sets = None
    return lo, hi, figures, sets


def _sentence_side(p: PassageText, index: int) -> PassageSide:
    lo, hi, figures, sets = _sentence_window(p, index)
    if sets is not None:
        members = sets[figures.index(index)]
    else:
        members = [(q.group, q.member) for q in _quals_between(p, lo, hi)]
    return _side(p, "sentence", [(lo, hi)], members, _period_split(sets))


def passage_side(p: PassageText, index: int) -> PassageSide:
    """The layout around the figure at p.spans[index], read from its line when the line is table-like."""
    fs, _ = p.spans[index]
    li = bisect_right(p.line_starts, fs) - 1
    ls, le = p.lines[li]
    if le - ls > MAX_LINE_CHARS:
        return _sentence_side(p, index)
    line = p.masked[ls:le]
    if "|" in line:
        cells = _cells(p.masked, ls, le)
        if sum(1 for a, b in cells if p.masked[a:b].strip() or _span_indexes(p, a, b)) >= 2:
            return _table_side(p, index, li, cells)
    bare = not _has_words(p.masked, ls, le)
    if bare or len(_span_indexes(p, ls, le)) >= 2:
        return _value_line_side(p, index, li, bare)
    return _sentence_side(p, index)


def _related(a: str, b: str) -> bool:
    return PARENT_MEMBER.get(a) == b or PARENT_MEMBER.get(b) == a


def _may_be_split(group: str, member: str, stems: frozenset) -> bool:
    """Whether a distinctive word of the member's multi-word name is in the passage.

    The name may then have been cut by a line break the join did not bridge, so a
    missing member is not read as a different group.
    """
    return any(word in stems for word in _SPLIT_WORDS.get((group, member), ()))


def compare(side: ClaimSide, passage: PassageSide) -> ContextResult:
    """Context status of one figure: conflicting, weak, consistent or unverified, with its evidence.

    A different member of the same group is a conflict, except when it is the parent
    or child of the claim's member (refugees and refugee returnees): then the figure
    may be either, and the status is weak. A different year or quarter is a conflict
    only in table cells, columns and aligned values, or in a segment where several
    figures each have their own period; elsewhere it is weak.
    """
    members = dict(passage.members)
    period_firm = passage.basis in PERIOD_FIRM_BASES or passage.period_split
    conflicts: list[tuple[str, str]] = []
    matched = False
    capped = False
    related = False
    period_loose = False
    split = False
    incomplete = False
    for group, member in side.qualifiers:
        named = members.get(group)
        if not named:
            continue
        if named == {member}:
            matched = True
        elif member in named:
            capped = capped or group in CAPPED_GROUPS
        elif group in PERIOD_GROUPS and not period_firm:
            period_loose = True
        elif any(_related(member, other) for other in named):
            related = True
        elif not passage.members_complete:
            incomplete = True
        elif _may_be_split(group, member, passage.stems):
            split = True
        else:
            for other in sorted(named):
                if (member, other) not in conflicts:
                    conflicts.append((member, other))
    found = tuple(surface for surface, term_stem in side.terms if term_stem in passage.stems)
    missing = tuple(surface for surface, term_stem in side.terms if term_stem not in passage.stems)
    overlap = len(found) / len(side.terms) if side.terms else 0.0

    def result(status: str, reason: str = "") -> ContextResult:
        return ContextResult(status, passage.basis, found, missing, tuple(conflicts), reason)

    if conflicts:
        return result("conflicting")
    if capped:
        return result("weak", "several groups named near the figure")
    if related:
        return result("weak", "a related group is named near the figure")
    if period_loose:
        return result("weak", "a different year or quarter is named near the figure")
    if split:
        return result("weak", "group name may be split across lines")
    if incomplete:
        return result("weak", "a claim group is not in the table header that was read")
    if matched:
        if not side.english_like or not side.terms or overlap >= GROUP_MATCH_MIN_OVERLAP:
            return result("consistent")
        return result("weak", "few claim words appear next to the figure")
    if not side.english_like:
        return result("unverified", "claim language not comparable; only known qualifiers were checked")
    if not side.terms:
        return result("unverified", "no claim terms to compare")
    if overlap >= CONSISTENT_MIN_OVERLAP:
        return result("consistent")
    return result("weak", "few claim words appear next to the figure")
