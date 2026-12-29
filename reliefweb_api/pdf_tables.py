"""Read numeric tables from report PDFs without a model.

ReliefWeb reports rarely draw a full grid around their tables, so the reader looks
for numbers that line up in columns, takes the text to their left as row labels and
the text above them as column headers.

Where a table does have drawn or shaded cells, a second reader takes rows, columns and
merged headers from these cells. When both readers find a table in the same place, it is
only returned if they agree.

A wrong pairing of label and number is worse than a missing table. Every check
therefore rejects the whole table when it is in doubt, and a rejected table is only
counted, never returned.

What it cannot tell, so that a returned table may still need care:

- A table can be incomplete: rows or a last column that hold text instead of numbers,
  and rows separated by such text, may be missing. The cells returned are not affected.
- Without lines, a section name set exactly as close to the row above as a wrapped label
  is read as the end of that label.
- A single word closely above one column header is read as part of that header, also
  when it was meant for the next columns too.
- Without lines, two counts on two lines of one cell, next to a label on two lines, are
  read as two rows.
- In drawn cells, a shaded first row of text on a page without the real header is read as
  the header, and region names set only beside the first of several rows are left out.
- A value in one cell beside several rows, as a total for a region, is left empty in all of them.
- A first column that only numbers the rows and a last row without a name are left out.
- A table that goes on over a page break is returned as one table per page. The rest is only read
  when nothing but page headers and footers stands between the two parts.
- Text drawn in the invisible render mode, or covered by a shape, is read as visible.
"""

from __future__ import annotations

import bisect
import io
import json
import logging
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from statistics import median

logger = logging.getLogger(__name__)

READER_VERSION = 3  # raise it when results change: stored reports are then read again

# Dashboards and maps with very many glyphs take seconds per page and hold no table
# this reader can accept.
MAX_PAGE_CHARS = 25_000
MAX_PAGE_SHAPES = 30_000
MAX_PAGE_EDGES = 6_000
MAX_CROSSINGS = 6_000  # of drawn lines on one page: finding cells takes about 1 s for these
MAX_SHADED_BOXES = 3_000
MAX_SHADING_PAIRS = 5_000_000  # boxes times cell borders to compare them with
MIN_ROWS = 3
MAX_LABEL_CHARS = 220
MAX_LABEL_LINES = 12  # above or below the values of one row
MAX_HEADER_LINES = 8
# Points: a gap this small next to the table means that a column was cut off.
NEIGHBOUR_GAP = 60.0

_UNIT = r"(?:%|[KkMB]|bn|mn|m|million|billion|YER|USD|CHF|EUR)"
_NUMBER = re.compile(
    rf"^[<>≤≥~≈+\-−–(▲▼]*\s*(?:US\$|[$€£]|USD|CHF|EUR|YER)?\s*[+\-−–]?\d[\d.,]*(?:\s\d{{3}})*(?:/\d+)?\s*{_UNIT}?(?:/{_UNIT})?\)?\*?"
    r"(?:\s*\(\d[\d.,]*\s*%\)|\s*\|\s*\d[\d.,]*\s*%)?$"  # "12 (40%)", "12 | 40%"
)
_NO_VALUE = {"-", "–", "—", "--", "…", "...", "n/a", "N/A", "NA", "NR", "n.a."}
_YEAR = re.compile(r"^(?:19|20)\d\d\*?$")
_PAGE_NUMBER = re.compile(r"\bpage\s+\d+|(?<=\s[|–—•-]\s)\d+$|^\d+(?=\s[|–—•-]\s)", re.IGNORECASE)
_ICON = re.compile(r"[\ue000-\uf8ff]")  # private-use glyphs: icon fonts
_HEADER_WORD = re.compile(r"(?!(?:to|and|or|à|et|a|y)\b)[^\W\d_]+")
_CAPTION = re.compile(r"(?:table|tableau|tabla|cuadro|figure|figura|graphique|gráfico)\s*\d", re.IGNORECASE)
_RANGE = re.compile(r"^\d+\s*(?:[-–]\s*\d+|\+)(?:\s+[^\W\d_]+)*$")
_SHARE = re.compile(r"^(?:\(.*\)|[\d.,]+\s*%)$")
_CONTENTS = re.compile(r"\b(?:contents|sommaire|table des matières|contenido|índice)\b", re.IGNORECASE)
_UNREADABLE = "\ufffd"
# Doubts of the first reader that drawn cells do not remove.
_LASTING_DOUBTS = {
    "cell outside columns",
    "header cell between columns",
    "labels are ambiguous",
    "numbers in the header",
    "overprinted text",
    "row of years",
    "table of contents",
    "text rows above the numbers",
    "two cells in one place",
    "unclear group header",
    "unplaced text",
    "unreadable text",
    "values on two lines",
    "values run together",
}
# Those of them that are settled by a plain grid: one header row, no merged cell.
_SETTLED_BY_GRID = {
    "cell outside columns",
    "labels are ambiguous",
    "text rows above the numbers",
    "unclear group header",
    "unplaced text",
    "values on two lines",
}
_ROW_NUMBER_HEADER = re.compile(
    r"(?:no|n[°ºo]|nr|№|#|s\.?\s*/?\s*n[°ºo]?|sr|sl|num(?:ber|éro|ero)?|rank(?:ing)?|rang|priorit(?:y|é)|prioridad)"
    r"\.?(?:\s*no\.?)?",
    re.IGNORECASE,
)
_YEAR_HEADER = re.compile(
    r"(?:(?:fiscal|calendar) )?years?|années?|ans?|años?|anos?|(?:ipc )?phase|severity(?: (?:level|phase))?|sévérité|severidad",
    re.IGNORECASE,
)
_YEAR_LABEL = re.compile(r"(?:19|20)\d\d(?:\s*[-–/]\s*(?:(?:19|20)?\d\d))?\*?|[0-6]\+?")


@dataclass
class PdfTable:
    page: int  # 1-based
    title: str
    header: list[str]  # one entry per column, the label column first
    rows: list[list[str]]
    bbox: tuple[float, float, float, float]  # x0, top, x1, bottom in points


@dataclass
class TableResult:
    tables: list[PdfTable] = field(default_factory=list)
    rejected: Counter = field(default_factory=Counter)  # reason -> count
    skipped_pages: list[int] = field(default_factory=list)


@dataclass
class _Cell:
    text: str
    x0: float
    x1: float
    size: float
    crossed: bool = False  # a vertical line runs through the text
    box: tuple[float, float] | None = None  # the vertical lines on both sides, if drawn

    @property
    def is_value(self) -> bool:
        return self.text in _NO_VALUE or bool(_NUMBER.match(self.text))

    @property
    def is_number(self) -> bool:
        return self.text not in _NO_VALUE and bool(_NUMBER.match(self.text))


@dataclass
class _Line:
    y: float  # vertical centre
    top: float
    bottom: float
    cells: list[_Cell]


@dataclass
class _Rule:
    x0: float
    x1: float
    y: float


class _Reject(Exception):
    """The candidate cannot be read with certainty; the message is the reason."""


class _TooSmall(_Reject):
    """Aligned numbers on one or two lines: not a table, so not worth counting."""


def _overlap(a0: float, a1: float, b0: float, b1: float) -> float:
    return min(a1, b1) - max(a0, b0)


# --- page layout -----------------------------------------------------------------


def _footnote_marks(chars: list[dict]) -> set[int]:
    """Ids of raised digits attached to a word or number ("194,342,769²¹")."""
    glyphs = [c for c in chars if c["text"].strip() and c.get("upright", True)]
    by_x1 = sorted(glyphs, key=lambda c: c["x1"])
    ends = [c["x1"] for c in by_x1]
    marks: dict[int, dict] = {}  # id(char) -> the full-size char it follows
    for c in sorted(glyphs, key=lambda c: c["x0"]):
        if not (c["text"].isdigit() or c["text"] in ",*"):
            continue
        near = by_x1[bisect.bisect_left(ends, c["x0"] - 3) : bisect.bisect_right(ends, c["x0"] + 3)]
        for previous in near:
            base = marks.get(id(previous), previous)
            if previous is c or not base["top"] - c["size"] < c["top"] < base["bottom"]:
                continue
            # Some reports raise footnote digits without making them smaller.
            smaller = c["size"] <= 0.93 * base["size"]
            rise = (base["bottom"] - c["bottom"]) / base["size"]
            # More than two thirds up is the line above in tightly set text.
            if (0.12 if smaller else 0.3) < rise < 0.65:
                marks[id(c)] = base
                break
    return set(marks)


def _cells(words: list[dict]) -> list[_Cell]:
    cells: list[_Cell] = []
    for w in sorted(words, key=lambda w: w["x0"]):
        size = w["bottom"] - w["top"]
        # Between digits only a normal space may be a thousands separator.
        digits = bool(cells) and cells[-1].text[-1].isdigit() and w["text"][0].isdigit()
        if cells and w["x0"] - cells[-1].x1 < (0.33 if digits else 0.45) * max(size, cells[-1].size):
            last = cells[-1]
            last.text += " " + w["text"]
            last.x1 = max(last.x1, w["x1"])
            last.size = max(last.size, size)
        else:
            cells.append(_Cell(w["text"], w["x0"], w["x1"], size))
    return cells


def _lines(words: list[dict]) -> list[_Line]:
    groups: list[tuple[float, list[dict]]] = []
    for w in sorted(words, key=lambda w: w["top"] + w["bottom"]):
        y = (w["top"] + w["bottom"]) / 2
        if groups and abs(y - groups[-1][0]) < 0.35 * (w["bottom"] - w["top"]) + 0.5:
            groups[-1][1].append(w)
        else:
            groups.append((y, [w]))
    return [_Line(y, min(w["top"] for w in ws), max(w["bottom"] for w in ws), _cells(ws)) for y, ws in groups]


def _word_text(word: dict, hidden: set[int]) -> str:
    """The word, or a marker when it may be hidden or two texts are printed over each other."""
    chars = [c for c in word["chars"] if c["text"].strip()]
    if any(id(c) in hidden for c in chars):
        return _UNREADABLE
    stacked = sum(
        _overlap(a["x0"], a["x1"], b["x0"], b["x1"]) > 0.75 * min(a["x1"] - a["x0"], b["x1"] - b["x0"])
        for a, b in zip(chars, chars[1:], strict=False)
    )
    return _UNREADABLE if stacked >= 2 else word["text"]


def _is_white(color, space: str = "") -> bool:
    if space in ("Separation", "DeviceN", "Pattern", "Indexed"):
        return False  # a full tint of an ink is written like white
    if isinstance(color, (int, float)):
        color = (color,)
    if not isinstance(color, (tuple, list)) or not all(isinstance(c, (int, float)) for c in color):
        return False
    return all(c <= 0.02 for c in color) if len(color) == 4 else bool(color) and all(c >= 0.98 for c in color)


def _outside_page(page) -> set[int]:
    """Ids of characters outside the visible part of the page."""
    x0, top, x1, bottom = page.cropbox
    return {id(c) for c in page.chars if c["x1"] <= x0 or c["x0"] >= x1 or c["bottom"] <= top or c["top"] >= bottom}


def _white_on_white(page) -> set[int]:
    """Ids of white characters with no background found: hidden, or on one that was missed."""
    white = [c for c in page.chars if _is_white(c.get("non_stroking_color"), str(c.get("ncs") or ""))]
    if not white:
        return set()
    shapes = [s for s in page.rects + page.curves if s.get("fill") and not _is_white(s.get("non_stroking_color"))]
    backgrounds = [(s["x0"], s["top"], s["x1"], s["bottom"]) for s in shapes + page.images]
    found = set()
    for c in white:
        x, y = (c["x0"] + c["x1"]) / 2, (c["top"] + c["bottom"]) / 2
        if not any(a <= x <= b and t <= y <= u for a, t, b, u in backgrounds):
            found.add(id(c))
    return found


def _page_layout(page) -> tuple[list[_Line], list[_Rule], list[dict]]:
    marks = _footnote_marks(page.chars) | _outside_page(page)
    hidden = _white_on_white(page)
    rules = [_Rule(e["x0"], e["x1"], e["top"]) for e in page.edges if e["orientation"] == "h"]
    clean = page.filter(lambda o: id(o) not in marks and not _ICON.match(o.get("text") or ""))
    words = clean.extract_words(x_tolerance_ratio=0.15, y_tolerance=2, return_chars=True)
    words = [{**w, "text": _word_text(w, hidden)} for w in words if w.get("upright", True)]
    lines = _lines(words)
    uprights = {(round(e["x0"], 1), e["top"], e["bottom"]) for e in page.edges if e["orientation"] == "v"}
    for line in lines:
        xs = sorted({x for x, top, bottom in uprights if top < line.y < bottom})
        for cell in line.cells:
            left, right = bisect.bisect(xs, cell.x0 + 2), bisect.bisect(xs, cell.x1 - 2)
            cell.crossed = left < right
            if left == right and 0 < left < len(xs):
                cell.box = (xs[left - 1], xs[left])
    return lines, rules, words


# --- finding candidates ----------------------------------------------------------


def _is_year_row(line: _Line, x0: float = 0.0, x1: float = float("inf")) -> bool:
    numbers = [c.text for c in line.cells if c.is_number and _overlap(c.x0, c.x1, x0, x1) > 0]
    return bool(numbers) and all(_YEAR.match(t) for t in numbers)


def _aligned(a: _Cell, b: _Cell) -> bool:
    return min(abs(a.x0 - b.x0), abs(a.x1 - b.x1), abs(a.x0 + a.x1 - b.x0 - b.x1) / 2) < 4


def _merge_spans(spans: list[list[float]]) -> list[list[float]]:
    merged: list[list[float]] = []
    for span in sorted(spans):
        if merged and _overlap(*merged[-1], *span) > 0:
            merged[-1][1] = max(merged[-1][1], span[1])
        else:
            merged.append(list(span))
    return merged


def _candidates(lines: list[_Line]) -> list[tuple[list[int], list[list[float]]]]:
    """(line indexes, value column spans) of number columns that share their rows."""
    columns: list[list[tuple[int, _Cell]]] = []
    for i, line in enumerate(lines):
        if len(line.cells) < 2 or _is_year_row(line):
            continue
        for cell in (c for c in line.cells if c.is_value):
            for column in columns:
                j, last = column[-1]
                if j != i and line.y - lines[j].y < 75 and _aligned(cell, last):
                    column.append((i, cell))
                    break
            else:
                columns.append([(i, cell)])
    columns = [c for c in columns if len(c) >= MIN_ROWS]

    groups: list[tuple[set[int], list[list[float]]]] = []
    for column in sorted(columns, key=len, reverse=True):
        rows = {i for i, _ in column}
        span = [min(c.x0 for _, c in column), max(c.x1 for _, c in column)]
        for group_rows, spans in groups:
            if len(rows & group_rows) >= 0.6 * min(len(rows), len(group_rows)):
                group_rows |= rows
                spans.append(span)
                break
        else:
            groups.append((rows, [span]))

    result: list[tuple[list[int], list[list[float]]]] = []
    for rows, spans in groups:
        spans = _merge_spans(spans)
        inside = [c for i in rows for c in lines[i].cells if any(_overlap(c.x0, c.x1, *s) > 0 for s in spans)]
        if not any(c.is_number for c in inside):
            continue
        # Rows whose numbers sit in the same columns but are aligned differently.
        for i in range(max(min(rows) - 3, 0), min(max(rows) + 4, len(lines))):
            if i not in rows and not _is_year_row(lines[i]):
                values = [c for c in lines[i].cells if c.is_value]
                if values and any(_overlap(c.x0, c.x1, *s) > 0 for c in values for s in spans):
                    rows.add(i)
        result.append((sorted(rows), spans))
    return result


# --- reading one candidate -------------------------------------------------------


def _split_at_headers(lines: list[_Line], rows: list[int], spans: list[list[float]]) -> list[list[int]]:
    """Split where text appears inside a value column: a second header starts there."""
    parts: list[list[int]] = [[rows[0]]]
    for previous, current in zip(rows, rows[1:], strict=False):
        between = [c for line in lines[previous + 1 : current] for c in line.cells]
        if any(_overlap(c.x0, c.x1, *s) > 1 and not c.is_value for c in between for s in spans):
            parts.append([])
        parts[-1].append(current)
    return parts


def _text_columns(lines: list[_Line], rows: list[int], values: list[list[float]]) -> list[list[float]]:
    """Text columns left of the last value column; the leftmost one holds the labels."""
    found: list[list[float]] = []
    for edge in ("x0", "x1"):
        stacks: list[list[_Cell]] = []
        for i in rows:
            for cell in lines[i].cells:
                if cell.is_value or cell.x1 > values[-1][1] or any(_overlap(cell.x0, cell.x1, *v) > 0 for v in values):
                    continue
                for stack in stacks:
                    if abs(getattr(stack[0], edge) - getattr(cell, edge)) < 2.5:
                        stack.append(cell)
                        break
                else:
                    stacks.append([cell])
        found += [
            [min(c.x0 for c in s), max(c.x1 for c in s)] for s in stacks if len(s) >= max(MIN_ROWS, 0.5 * len(rows))
        ]
    return _merge_spans(found)


def _column_of(cell: _Cell, columns: list[list[float]]) -> int | None:
    hits = [j for j, c in enumerate(columns) if _overlap(cell.x0, cell.x1, *c) > 1]
    if len(hits) > 1:
        raise _Reject("cell spans columns")
    return hits[0] if hits else None


class _LabelFitter:
    """Decide which text lines above and below belong to the label of each row.

    ``ys`` are the row positions, ``own[r]`` says whether row r has label text on its own
    line, and ``extra[r]`` lists the label-only lines before row r (the last entry: those
    after the last row). Labels are either centred on their row or start on it, in the
    same way for the whole table. A layout with no reading, or with several equally good
    ones, is rejected.
    """

    def __init__(
        self,
        ys: list[float],
        own: list[bool],
        extra: list[list[float]],
        cuts: list[float],
        size: float,
        edges: list[float],
    ):
        self.ys, self.own, self.extra, self.cuts, self.size = ys, own, extra, cuts, size
        self.edges = edges  # all lines drawn there, also those too close to text to be cuts
        self.max_gap = 1.6 * size

    def _cut_between(self, a: float, b: float) -> bool:
        return any(a < cut < b for cut in self.cuts)

    def _separate(self, a: float, b: float) -> bool:
        return b - a > self.max_gap or self._cut_between(a, b)

    def _block_ok(self, r: int, above: list[float], below: list[float], centred: bool) -> bool:
        y = self.ys[r]
        block = above + ([y] if self.own[r] else []) + below
        if not block or self._cut_between(min(block[0], y), max(block[-1], y)):
            return False
        if any(b - a > self.max_gap for a, b in zip(block, block[1:], strict=False)):
            return False
        if centred:
            return abs((block[0] + block[-1]) / 2 - y) < 0.3 * self.size
        return self.own[r] and not above

    def _free_ok(self, r: int, used: int, above: int) -> bool:
        """Lines between two labels that belong to neither must stand clearly apart."""
        lines = self.extra[r]
        free = lines[used : len(lines) - above]
        if not free:
            return True
        if r == 0:  # header text, unless it stands as close as a wrapped label
            return self._separate(free[-1], lines[len(lines) - above] if above else self.ys[r])
        before = lines[used - 1] if used else self.ys[r - 1]
        if r == len(self.ys):
            return self._separate(before, free[0])
        after = lines[len(lines) - above] if above else self.ys[r]
        chain = [before, *free, after]
        return all(self._separate(a, b) for a, b in zip(chain, chain[1:], strict=False))

    def _solve(self, centred: bool) -> tuple[int, int, tuple] | None:
        """(free lines, number of best readings, one best reading) or None."""
        # Key: how many lines after row r-1 that row already took.
        states: dict[int, tuple[int, int, tuple]] = {0: (0, 1, ())}
        for r in range(len(self.ys)):
            before, after = self.extra[r], self.extra[r + 1]
            following: dict[int, tuple[int, int, tuple]] = {}
            for used, (cost, ways, chosen) in states.items():
                for a in range(min(len(before) - used, MAX_LABEL_LINES) + 1):
                    if not self._free_ok(r, used, a):
                        continue
                    new_cost = cost + (len(before) - used - a if r else 0)
                    for b in range(min(len(after), MAX_LABEL_LINES) + 1):
                        if not self._block_ok(r, before[len(before) - a :], after[:b], centred):
                            continue
                        old = following.get(b)
                        if old is None or new_cost < old[0]:
                            following[b] = (new_cost, ways, (*chosen, (a, b)))
                        elif new_cost == old[0]:
                            following[b] = (new_cost, old[1] + ways, old[2])
            states = following
        final = [s for used, s in states.items() if self._free_ok(len(self.ys), used, 0)]
        if not final:
            return None
        best = min(s[0] for s in final)
        final = [s for s in final if s[0] == best]
        return best, sum(s[1] for s in final), final[0][2]

    def _wraps_like_rows(self, reading: tuple) -> bool:
        """Lines of one label must be evenly set, and closer than the next row or section."""
        blocks: list[list[float]] = []
        between: set[int] = set()  # blocks that are the second half of one label
        used = 0
        for r, (above, below) in enumerate(reading):
            before, after = self.extra[r], self.extra[r + 1]
            if r:
                blocks += [[y] for y in before[used : len(before) - above]]
            block = before[len(before) - above :] + ([self.ys[r]] if self.own[r] else []) + after[:below]
            if not self.own[r] and above == below == 1:
                # No other label is left for a value that stands between two lines.
                blocks += [block[:1], block[1:]]
                between.add(len(blocks) - 1)
            else:
                blocks.append(block)
            used = below
        leading = [b - a for block in blocks for a, b in zip(block, block[1:], strict=False)]
        if not leading:
            return False
        apart = [
            b[0] - a[-1]
            for i, (a, b) in enumerate(zip(blocks, blocks[1:], strict=False), start=1)
            if i not in between and not any(a[-1] < edge < b[0] for edge in self.edges)
        ]
        if not self.cuts and max(leading) > 1.35 * self.size:
            return True
        return max(leading) > 1.15 * min(leading) or (bool(apart) and max(leading) > 0.9 * min(apart))

    def fit(self) -> tuple:
        """Per row: how many label lines directly above and below it belong to it."""
        centred, starting = self._solve(True), self._solve(False)
        solutions = [s for s in (centred, starting) if s and not self._wraps_like_rows(s[2])]
        if not solutions:
            raise _Reject("labels do not fit rows")
        best = min(s[0] for s in solutions)
        solutions = [s for s in solutions if s[0] == best]
        if any(s[1] > 1 for s in solutions) or len({s[2] for s in solutions}) > 1:
            raise _Reject("labels are ambiguous")
        return solutions[0][2]


def _boxed_columns(cell: _Cell, line: list[_Cell], columns: list[list[float]], leaves: list[bool]) -> list[int]:
    """Columns between the vertical lines around a header cell, if these lines tell.

    ``leaves`` says which columns have a header cell of their own between lines. Without
    these, wide boxes only mean that few lines are drawn.
    """
    if not cell.box:
        return []
    left, right = cell.box
    inside = [j for j, (a, b) in enumerate(columns) if left - 1 < (a + b) / 2 < right + 1]
    if len(inside) > 1:
        alone = not any(c is not cell and _overlap(c.x0, c.x1, left, right) > 0 for c in line)
        centred = abs(cell.x0 + cell.x1 - left - right) / 2 < 0.1 * (right - left)
        if 0 in inside or not alone or not all(leaves[j] for j in inside):
            return []
        if not centred and cell.x0 - left > 1.5 * cell.size:
            return []
    return inside


def _header_columns(cell: _Cell, line: list[_Cell], columns: list[list[float]], leaves: list[bool]) -> list[int]:
    """Columns below a header cell: several for a group header, none if it is unclear."""
    boxed = _boxed_columns(cell, line, columns, leaves)
    if boxed:
        return boxed
    shares = [_overlap(cell.x0, cell.x1, a, b) / min(cell.x1 - cell.x0, b - a) for a, b in columns]
    covered = [j for j, share in enumerate(shares) if share > 0.4]
    if covered:
        return covered
    touched = [j for j, share in enumerate(shares) if share > 0]
    return touched if len(touched) == 1 else []


def _title(lines: list[_Line], last: int, cell: _Cell) -> str:
    """The title that ends in this cell, with the lines it was wrapped from."""
    parts = [cell]
    for i in range(last - 1, max(last - 3, -1), -1):
        above: list[_Cell] = []
        for c in lines[i].cells:  # justified text has wide gaps
            if c.x0 - above[-1].x1 < 1.5 * c.size if above else abs(c.x0 - cell.x0) < 3 and abs(c.size - cell.size) < 1:
                above.append(c)
        if not above or lines[i + 1].top - lines[i].bottom > 0.5 * cell.size:
            break
        parts = above + parts
    return " ".join(c.text for c in parts)


def _check_title(cell: _Cell, columns: list[list[float]]) -> None:
    """A line over only some of the value columns is a group header, not a title."""
    first, x1 = columns[1][0], columns[-1][1]
    if cell.x0 > columns[0][1] and cell.x1 - cell.x0 < 0.5 * (x1 - first) and not _CAPTION.match(cell.text):
        raise _Reject("unclear group header")


def _group_columns(cell: _Cell, below: list[int], extents: list[list[float]], free: list[int]) -> list[int]:
    """All columns under a group header, found by its being centred over them."""
    fits: list[tuple[float, list[int]]] = []
    for a in range(below[0], 0, -1):
        for b in range(below[-1], len(extents)):
            if all(j in below or j in free for j in range(a, b + 1)):
                left, right = extents[a][0], extents[b][1]
                error = abs(cell.x0 + cell.x1 - left - right) / 2
                if error < 0.1 * (right - left):
                    fits.append((error, list(range(a, b + 1))))
    if not fits or (len(below) == 1 and (len(fits) > 1 or fits[0][1] == below)):
        raise _Reject("unclear group header")
    return min(fits)[1]


def _read_header(
    lines: list[_Line], rules: list[_Rule], rows: list[int], columns: list[list[float]], taken: set[int]
) -> tuple[list[str], str, tuple[int, str] | None]:
    """Read upwards from the first row.

    Returns the header text per column, the title, and the line (index, text) between
    header and first row that names the group of rows below it, if there is one.
    """
    x0, x1 = columns[0][0], columns[-1][1]
    header: list[list[str]] = [[] for _ in columns]
    title = ""
    group: tuple[int, str] | None = None
    group_over: list[int] = []
    overhangs = False
    first = rows[0]
    pitch = sorted(lines[b].y - lines[a].y for a, b in zip(rows, rows[1:], strict=False))[(len(rows) - 1) // 2]
    previous = lines[first].top
    used = full_lines = 0
    full_y, full_plain = 0.0, False
    years_with_label = False
    extents = [list(c) for c in columns]  # columns including their header text
    lowest: list[_Cell | None] = [None] * len(columns)  # the header text nearest above
    tops = [0.0] * len(columns)
    leaves = [False] * len(columns)
    text_size = 0.0
    for i in range(first - 1, -1, -1):
        if i in taken:
            previous = lines[i].top
            continue
        line = lines[i]
        cells = [c for c in line.cells if c.x1 > x0 - 2 and c.x0 < x1 + 2]
        beyond = next((c for c in line.cells if c.x0 >= x1 + 2), None)
        if beyond and previous - line.bottom < 2.2 * beyond.size:
            near = beyond.x0 < x1 + (1 if header[-1] else 2) * beyond.size
            if (near and len(cells) > 1) or (beyond.box and beyond.box[0] < sum(columns[-1]) / 2):
                raise _Reject("neighbouring column")
        if not cells:
            continue
        # The header may stand as far from the first row as the rows from each other.
        size = max(c.size for c in cells)
        reach = 2.2 * size
        if not any(header) and group is None:
            reach = max(reach, 1.2 * pitch)
        gap = previous - line.bottom
        spans = [_header_columns(c, cells, columns, leaves) for c in cells]
        # Above a complete header only group headers may keep a distance.
        if all(header) and not any(len(span) > 1 and 0 not in span for span in spans):
            reach = min(reach, size)
        if gap > reach:
            # Text cells one row above a complete header: that header is itself a row.
            over = {j for c in cells for j, col in enumerate(columns) if _overlap(c.x0, c.x1, *col) > 0}
            if all(header) and gap < max(2.2 * size, 1.2 * pitch) and len(cells) > 1 and len(over) > 0.7 * len(columns):
                raise _Reject("text rows above the numbers")
            if len(cells) == 1 and all(header) and gap < 2.2 * size:
                # A group name stands right above the headers it covers, a chart legend does not.
                under = [tops[j] for j, col in enumerate(columns) if _overlap(cells[0].x0, cells[0].x1, *col) > 0]
                if not under or min(under) - line.bottom < 2.2 * size:
                    _check_title(cells[0], columns)
            title = (
                _title(lines, i, cells[0]) if len(cells) == 1 and gap < 2.2 * size and size >= 0.95 * text_size else ""
            )
            break
        covered = spans[0]
        lone = len(cells) == 1 and cells[0].x0 < columns[1][0] and 0 in covered
        if len(cells) == 1 and not used:
            group, group_over = (i, cells[0].text), covered
            # A header lines up with one side of its column, a group name does not.
            if covered:
                sides = (columns[covered[0]][0] - cells[0].x0, cells[0].x1 - columns[covered[0]][1])
                overhangs = min(abs(side) for side in sides) > 0.3 * size
            previous, used = line.top, 1
            continue
        if group and len(group_over) == 1 and used == 1 and gap < 0.4 * size:
            header[group_over[0]].append(group[1])  # it only continues a wrapped header
            group = None
        elif group and len(group_over) == 1 and (group[1][0] == "(" or (group_over != [0] and not overhangs)):
            header[group_over[0]].append(group[1])
            group = None
        middle = abs(cells[0].x0 + cells[0].x1 - x0 - x1) / 2 < 0.03 * (x1 - x0) and len(covered) > 1
        over_all = (lone or (len(cells) == 1 and middle)) and all(header[1:]) and (header[0] or len(covered) > 1)
        wide_box = len(cells) == 1 and len(_boxed_columns(cells[0], cells, columns, leaves)) > 1
        if not wide_box and (over_all or (len(cells) == 1 and all(header) and gap > 0.4 * size)):
            _check_title(cells[0], columns)
            title = _title(lines, i, cells[0])
            break
        if _CAPTION.match(cells[0].text):
            title = cells[0].text
            for a, b in zip(cells, cells[1:], strict=False):
                if b.x0 - a.x1 > 3 * size:
                    break
                title += " " + b.text
            break
        if any(c.is_number and not _YEAR.match(c.text) for c in cells):
            break
        if any(c.x1 - c.x0 > 0.7 * (x1 - x0) for c in cells):
            title = _title(lines, i, cells[0]) if lone else ""
            break
        text_size = max(text_size, size)
        used += 1
        if used > MAX_HEADER_LINES:
            raise _Reject("header too long")
        full_lines += 0 in spans[0] and len(spans) > 1
        full = len({j for span in spans for j in span}) == len(columns)
        # Two such lines as far apart as the rows: the lower one may be a row of text.
        plain = full and all(len(span) == 1 for span in spans)
        if full_lines > 3 or (
            full and full_y and full_y - line.y > (1.35 * size if plain and full_plain else 0.9 * pitch)
        ):
            raise _Reject("text rows above the numbers")
        if years_with_label and 0 in spans[0] and len(spans) > 1:
            raise _Reject("row of years")
        full_y, full_plain = (line.y, plain) if full else (full_y, full_plain)
        years_with_label = years_with_label or (0 in spans[0] and _is_year_row(line, columns[1][0], x1))
        free = [j for j in range(1, len(columns)) if header[j] and not any(j in span for span in spans)]
        pieces: list[list[_Cell]] = [[] for _ in columns]
        shared = [False] * len(columns)
        for cell, below in zip(cells, spans, strict=True):
            if not below:
                raise _Reject("header cell between columns")
            if len(below) > 1 and cell.crossed:
                raise _Reject("header cells run together")
            lower = lowest[below[0]]
            if (
                lower
                and len(_boxed_columns(cell, cells, columns, leaves)) < 2
                and 0 not in below
                and (below[0] - 1 in free or below[-1] + 1 in free)
            ):
                space = min(tops[j] for j in below) - line.bottom
                ruled = any(
                    line.y < rule.y < line.bottom + space + 0.3 * size
                    and _overlap(rule.x0, rule.x1, cell.x0, cell.x1) > 0
                    for rule in rules
                )
                # Between lines, wrapped text may be set loosely; the cells beside it are
                # then centred on it, while leaf headers below a group share one line.
                beside = [j for j in (below[0] - 1, below[-1] + 1) if j in free]
                boxed = _boxed_columns(cell, cells, columns, leaves) and all(
                    abs(tops[j] - tops[below[0]]) > 0.2 * size for j in beside
                )
                wrapped = not ruled and space < (0.9 if boxed else 0.4) * size and _aligned(cell, lower)
                if not wrapped and len(_boxed_columns(cell, cells, columns, leaves)) == 1:
                    raise _Reject("unclear group header")  # its box says one column, its place a group
                if len(below) > 1 or not wrapped:
                    below = _group_columns(cell, below, extents, free)
            for j in below:
                pieces[j].append(cell)
                shared[j] = shared[j] or len(below) > 1
                leaves[j] = leaves[j] or _boxed_columns(cell, cells, columns, leaves) == [j]
        for j, parts in enumerate(pieces):
            if len(parts) > 1 and shared[j]:
                raise _Reject("unclear group header")
            if parts:
                header[j].insert(0, " ".join(c.text for c in parts))
                lowest[j], tops[j] = _Cell("", parts[0].x0, parts[-1].x1, size), line.top
                if not shared[j]:
                    extents[j] = [min(extents[j][0], parts[0].x0), max(extents[j][1], parts[-1].x1)]
        previous = line.top
    # One line of text between number rows, all equally far apart, is a row and no header.
    if used == 1 and i and not title:
        above = lines[i]
        numbers = [c for c in above.cells if c.is_number and any(_overlap(c.x0, c.x1, *col) > 0 for col in columns[1:])]
        if numbers and not _is_year_row(above) and previous - above.bottom < 1.2 * pitch:
            raise _Reject("text rows above the numbers")
    # What was taken as the title may be the name of a group of rows below the real header.
    if title and i and lines[i].top - lines[i - 1].bottom < 1.2 * pitch:
        over = {j for c in lines[i - 1].cells for j, col in enumerate(columns) if _overlap(c.x0, c.x1, *col) > 0}
        if len(lines[i - 1].cells) > 2 and 0 in over and len(over) > 0.7 * len(columns):
            raise _Reject("text rows above the numbers")
    if group and len(group_over) == 1 and group_over != [0] and not header[group_over[0]]:
        header[group_over[0]].append(group[1])
        group = None
    # "Share" next to "2026 Share" lacks the group header that tells the two apart.
    last = [h[-1] if h else "" for h in header]
    if any(len(h) == 1 and last.count(h[0]) > 1 for h in header[1:]) or len({*map(tuple, header)}) < len(header):
        raise _Reject("repeated column headers")
    if title[:1].islower() or title[:1] in ")-–,;":  # only the end of a sentence was found
        title = ""
    return [" ".join(h) for h in header], title, group


def _only_shares(values: list[str]) -> bool:
    return all(_SHARE.match(v) for v in values if v and v not in _NO_VALUE)


def _in_pairs(joined: list[bool]) -> bool:
    """Whether rows come two by two; ``joined[r]`` ties row r to the next one."""
    twice = any(a and b for a, b in zip(joined, joined[1:], strict=False))
    return not twice and sum(joined) >= max(2, 0.4 * len(joined))


def _read_rows(
    lines: list[_Line], rules: list[_Rule], rows: list[int], values: list[list[float]], page: int
) -> PdfTable:
    while rows and _is_year_row(lines[rows[0]], values[0][0], values[-1][1]):
        rows = rows[1:]  # years above the first row are column headers
    if len(rows) < MIN_ROWS:
        raise _TooSmall("too few rows")
    text_columns = _text_columns(lines, rows, values)
    if not text_columns or text_columns[0][0] > values[0][0]:
        raise _Reject("no row labels")
    if any(t[0] > values[0][1] for t in text_columns):
        raise _Reject("text column between values")
    columns = _merge_spans([list(c) for c in text_columns + values])
    if len(columns) != len(text_columns) + len(values):
        raise _Reject("columns overlap")
    x0, x1 = columns[0][0], columns[-1][1]
    label_limit = columns[1][0]

    row_set = set(rows)
    grid: list[list[str]] = []
    own: list[bool] = []
    extra: list[list[int]] = [[]]
    size = sorted(c.size for i in rows for c in lines[i].cells)[sum(len(lines[i].cells) for i in rows) // 2]

    def label_cells(line: _Line) -> list[_Cell]:
        return [c for c in line.cells if c.x1 > x0 - 1 and c.x0 < label_limit - 1]

    outside = 0
    for i in range(max(rows[0] - 6, 0), min(rows[-1] + 7, len(lines))):
        line = lines[i]
        inside = rows[0] < i < rows[-1]
        near = [c for c in line.cells if x0 - NEIGHBOUR_GAP < c.x1 <= x0 - 1 or x1 + 1 <= c.x0 < x1 + NEIGHBOUR_GAP]
        # A number further right on the same line continues the row, however far away.
        right = next((c for c in line.cells if c.x0 >= x1 + 1), None)
        if (inside or i in row_set) and any(len(c.text) <= 25 for c in near):
            outside += 1
        elif i in row_set and right and (right.is_number or (right.text[0].isdigit() and len(right.text) <= 25)):
            outside += 1
        if i in row_set:
            grid.append([""] * len(columns))
            for cell in line.cells:
                if cell.x1 <= x0 - 1 or cell.x0 >= x1 + 1:
                    continue
                if cell.crossed and cell.is_value and " " in cell.text:
                    raise _Reject("values run together")
                j = _column_of(cell, columns)
                if j is None or grid[-1][j]:
                    raise _Reject("cell outside columns" if j is None else "two cells in one place")
                if j and list(columns[j]) in values and not cell.is_value:
                    raise _Reject("text in value column")
                grid[-1][j] = cell.text
            own.append(bool(grid[-1][0]))
            extra.append([])
            continue
        years = i > rows[-1] and _is_year_row(line, values[0][0], values[-1][1])
        if (
            years
            and label_cells(line)
            and line.y - lines[rows[-1]].y < 1.5 * (lines[rows[-1]].y - lines[rows[0]].y) / (len(rows) - 1)
        ):
            raise _Reject("row of years")
        labels = label_cells(line)
        others = [c for c in line.cells if c.x0 >= label_limit - 1 and c.x0 < x1 + 1]
        if inside and (others or len(labels) > 1):
            raise _Reject("unplaced text")
        if len(labels) == 1 and not others:
            extra[-1].append(i)
    if outside >= max(2, 0.15 * len(rows)):
        raise _Reject("neighbouring column")

    first_y, last_y = lines[rows[0]].y, lines[rows[-1]].y
    width = min(label_limit, x1) - x0
    cuts = sorted(
        {
            round(r.y, 1)
            for r in rules
            if first_y - 6 * size < r.y < last_y + 6 * size and _overlap(r.x0, r.x1, x0, label_limit) > 0.6 * width
        }
    )
    # An edge that runs through text is cell shading, not a line between rows.
    text_ys = [line.y for line in lines if label_cells(line)]
    cuts = [y for y in cuts if all(abs(y - t) > 0.4 * size for t in text_ys)]
    # Between lines set as close as wrapped text it is the shading of a single line.
    close = [(a, b) for a, b in zip(text_ys, text_ys[1:], strict=False) if a >= first_y and b - a < 1.35 * size]
    ruled = [y for y in cuts if not any(a < y < b for a, b in close)]
    ys = [lines[i].y for i in rows]
    gaps = [b - a for a, b in zip(ys, ys[1:], strict=False)]
    joined = [not any(a < y < b for y in cuts) for a, b in zip(ys, ys[1:], strict=False)]
    ruled_rows = sum(joined) < 0.5 * len(joined)
    for upper, lower, gap, open_ in zip(grid, grid[1:], gaps, joined, strict=False):
        # Two lines closer than the rows are one row when only they lack a line between
        # them, or when the lower one holds nothing but the shares of the upper one.
        below_count = _only_shares(lower[1:]) and not _only_shares(upper[1:])
        if (open_ and ruled_rows and gap < 1.6 * size) or (below_count and gap < 0.85 * median(gaps)):
            raise _Reject("values on two lines")
    if _in_pairs(joined):
        raise _Reject("values on two lines")
    reading = _LabelFitter(ys, own, [[lines[i].y for i in part] for part in extra], ruled, size, cuts).fit()

    taken: set[int] = set()
    body: list[list[str]] = []
    for r, (above, below) in enumerate(reading):
        before = extra[r][len(extra[r]) - above :]
        after = extra[r + 1][:below]
        free = [i for i in extra[r] if i not in taken and i not in before] if r else []
        sections = [label_cells(lines[i])[0].text for i in free]
        body += [[text] + [""] * (len(columns) - 1) for text in sections]
        taken.update(before, after)
        block = [*before, rows[r], *after] if grid[r][0] else before + after
        for a, b in zip(block, block[1:], strict=False):
            # Either shading inside one label, or a line between two rows set very close.
            drawn = any(lines[a].y < y < lines[b].y for y in cuts)
            if drawn and not label_cells(lines[b])[0].text[:1].islower():
                raise _Reject("labels are ambiguous")
        parts = [label_cells(lines[i])[0].text for i in before] + [grid[r][0]]
        parts += [label_cells(lines[i])[0].text for i in after]
        body.append([" ".join(p for p in parts if p), *grid[r][1:]])

    header, title, group = _read_header(lines, rules, rows, columns, taken)
    if group:
        taken.add(group[0])
        body.insert(0, [group[1]] + [""] * (len(columns) - 1))
    _check(header, title, body, len(text_columns))
    top = min(lines[i].top for i in {rows[0], *taken})
    bottom = max(lines[i].bottom for i in {rows[-1], *taken})
    if any(
        _UNREADABLE in cell.text and _overlap(cell.x0, cell.x1, x0, x1) > 0
        for line in lines
        if top - 8 * size < line.y < bottom + 3 * size
        for cell in line.cells
    ):
        raise _Reject("unreadable text")
    return PdfTable(page, title, header, body, (round(x0, 1), round(top, 1), round(x1, 1), round(bottom, 1)))


def _check(
    header: list[str], title: str, body: list[list[str]], text_columns: int, drawn: bool = False, years: bool = False
) -> None:
    """``drawn``: the cells have borders, so a label cannot be cut off or run into the next one."""
    if not all(re.search(r"[^\W\d_]|\d{4}|%", h) for h in header[1:]):
        raise _Reject("missing column header")
    if any(re.search(r"\d", h) and not _YEAR.match(h) and not _HEADER_WORD.search(h) for h in header[1:]):
        raise _Reject("numbers in the header")  # a row above was not recognised as one
    if any(re.search(r"(?:^|\s)[^\W\d_](?:\s[^\W\d_]){3}(?:\s|$)", h) for h in header):
        raise _Reject("rotated header")  # its letters may come in the wrong order
    if any(h.count("(") != h.count(")") for h in header):
        raise _Reject("incomplete column header")
    if any(len(h) > MAX_LABEL_CHARS for h in header) or any(len(row[0]) > MAX_LABEL_CHARS for row in body):
        raise _Reject("running text")
    cells = [cell for row in body for cell in row]
    if any(_UNREADABLE in cell for cell in [*header, *cells]):
        raise _Reject("overprinted text")
    if any(re.search(r"(\S)\1{4}", cell.replace(".", "")) for cell in [*header, *cells]):
        raise _Reject("overprinted text")
    if _CONTENTS.search(title) or any(re.fullmatch(r"[IVXLCivxlc]+", h) for h in header[1:]):
        raise _Reject("table of contents")
    if not drawn and len(body) > 1 and body[0][0][:1].islower() and body[1][0][:1].islower():
        raise _Reject("running text")
    if (header[0][:1].islower() and not drawn) or any(h in _NO_VALUE for h in header[1:]):
        raise _Reject("text rows above the numbers")  # the end of a wrapped row label
    if not drawn and any(row[0][:1].islower() and (len(row[0]) > 60 or not any(row[1:])) for row in body):
        raise _Reject("running text")
    if any(not re.search(r"[^\W\d_]", row[0]) and not (years and _YEAR_LABEL.fullmatch(row[0])) for row in body):
        raise _Reject("label without letters")
    # The same label twice means that the group it belongs to was not read.
    seen: set[tuple[str, ...]] = set()
    for row in body:
        key = tuple(row[:text_columns])
        if not any(row[1:]):
            seen.clear()
        elif key in seen:
            raise _Reject("repeated row labels")
        else:
            seen.add(key)
    filled = [row for row in body if any(row[1:])]
    # A share below its count, in the same cell: two lines of one row, not two rows.
    shares = [_only_shares(row[text_columns:]) for row in filled]
    if _in_pairs([not a and b for a, b in zip(shares, shares[1:], strict=False)]):
        raise _Reject("values on two lines")
    if sum(bool(c) for row in filled for c in row) < 0.7 * len(filled) * len(header):
        raise _Reject("too many empty cells")


# --- tables with drawn cells -----------------------------------------------------


@dataclass
class _Box:
    """One drawn cell: its rows and columns in the finest division of the grid, and its text."""

    x0: float
    top: float
    x1: float
    bottom: float
    rows: range = range(0)
    columns: range = range(0)
    words: list[dict] = field(default_factory=list)
    lines: list[_Line] = field(default_factory=list)
    text: str = ""


@dataclass
class _Drawn:
    """A table from drawn cells, with what a part of it on the next page needs."""

    table: PdfTable
    plain: bool  # one header row and no merged cell
    edges: list[tuple[float, float]]
    numeric: list[int]
    header_looks: list[list[tuple]]
    sections: bool  # rows stand under group names
    short: bool  # too few rows to be trusted alone
    shared: bool  # a value belongs to several rows and was left out


@dataclass
class _PageEnd:
    """What a page leaves for the next one."""

    lines: list[_Line] = field(default_factory=list)
    last: _Drawn | None = None


def _positions(values: list[float]) -> list[float]:
    found: list[float] = []
    for value in sorted(values):
        if not found or value - found[-1] > 2.5:  # double lines and rounded corners
            found.append(value)
    return found


def _nearest(value: float, positions: list[float]) -> int:
    return min(range(len(positions)), key=lambda i: abs(positions[i] - value))


def _boxes(cells: list[tuple], words: list[dict]) -> list[list[_Box | None]]:
    """The drawn cells with their text, as rows and columns; a merged cell appears repeatedly."""
    boxes = [_Box(*c) for c in cells if c[2] - c[0] > 4 and c[3] - c[1] > 4]
    xs = _positions([x for b in boxes for x in (b.x0, b.x1)])
    ys = _positions([y for b in boxes for y in (b.top, b.bottom)])
    if len(xs) < 3 or len(ys) < 2:
        raise _TooSmall("too few cells")
    grid: list[list[_Box | None]] = [[None] * (len(xs) - 1) for _ in ys[1:]]
    for box in boxes:
        box.columns = range(_nearest(box.x0, xs), _nearest(box.x1, xs))
        box.rows = range(_nearest(box.top, ys), _nearest(box.bottom, ys))
        for r in box.rows:
            for c in box.columns:
                if grid[r][c]:
                    raise _Reject("overlapping cells")
                grid[r][c] = box
    for word in words:
        x, y = (word["x0"] + word["x1"]) / 2, (word["top"] + word["bottom"]) / 2
        if not (xs[0] < x < xs[-1] and ys[0] < y < ys[-1]):
            continue
        box = grid[bisect.bisect(ys, y) - 1][bisect.bisect(xs, x) - 1]
        if box is None:
            raise _Reject("text outside cells")
        if word["x0"] < box.x0 - 3 or word["x1"] > box.x1 + 3:
            raise _Reject("text crosses a line")
        box.words.append(word)
    for box in boxes:
        box.lines = _lines(box.words)
        box.text = " ".join(cell.text for line in box.lines for cell in line.cells)
    # Strips that hold exactly the same cells come from lines that do not quite meet.
    grid = [
        row for r, row in enumerate(grid) if r == 0 or any(a is not b for a, b in zip(row, grid[r - 1], strict=True))
    ]
    grid = [row for row in grid if any(box and box.text for box in row)]
    # So do strips whose text all belongs to cells of the row above or below, when cells are a little uneven.
    own = [{id(box) for box in row if box and box.text} for row in grid]
    keep: list[int] = []
    for r in range(len(grid)):
        if not (keep and own[r] <= own[keep[-1]]) and not (r + 1 < len(grid) and own[r] < own[r + 1]):
            keep.append(r)
    grid = [grid[r] for r in keep]
    margin = 0  # empty cells left of the labels
    while grid and margin < len(grid[0]) and not any(row[margin] and row[margin].text for row in grid):
        margin += 1
    return [row[margin:] for row in grid]


def _is_plain_number(box: _Box | None) -> bool:
    return bool(box and _NUMBER.match(box.text) and not _YEAR.match(box.text))


def _is_data_row(row: list[_Box | None], years: bool = False) -> bool:
    label = row[0]
    named = label and (_HEADER_WORD.search(label.text) or (years and _YEAR_LABEL.fullmatch(label.text)))
    return bool(named) and any(_is_plain_number(b) for b in row if b is not label)


def _without_row_numbers(grid: list[list[_Box | None]], known: bool = False) -> list[list[_Box | None]]:
    """The grid without a first column that only counts the rows.

    ``known``: the header is on the page before.
    """
    numbered = [r for r, row in enumerate(grid) if row[0] and re.fullmatch(r"\d{1,3}\.?", row[0].text)]
    if not numbered or numbered[-1] - numbered[0] >= 2 * len(numbered):
        return grid
    numbers = [int(grid[r][0].text.rstrip(".")) for r in numbered]
    if any(b <= a for a, b in zip(numbers, numbers[1:], strict=False)):
        return grid
    width = grid[numbered[0]][0].columns.stop - grid[numbered[0]][0].columns.start
    if width >= len(grid[0]) or any(grid[r].count(grid[r][0]) != width for r in numbered):
        return grid
    first = numbered[0]
    head = next((row[0] for row in reversed(grid[:first]) if row[0] and row[0].text), None)
    if not known and not (head and _ROW_NUMBER_HEADER.fullmatch(head.text)):
        return grid
    if any(not (grid[r][width] and _HEADER_WORD.search(grid[r][width].text)) for r in numbered):
        return grid
    for row in grid[first:]:
        # A name in this column, as "Total", must reach into the next one to be kept.
        if row[0] and row[0].text and row[0] is not row[width] and not re.fullmatch(r"\d{1,3}\.?", row[0].text):
            return grid
    return [row[width:] for row in grid]


def _leaf_columns(grid: list[list[_Box | None]], data: list[list[_Box | None]]) -> list[int]:
    """The columns the data rows really have, without strips that only other rows divide."""
    leaves = [0]
    for c in range(1, len(grid[0])):
        if any(row[c] is not row[c - 1] for row in data) and any(
            row[c] and row[c].text and row[c] is not row[c - 1] for row in grid
        ):
            leaves.append(c)
    return leaves


def _rows_above(grid: list[list[_Box | None]], first: int, columns: list[int]) -> tuple[list[int], int]:
    """(header rows, first body row) above the first data row.

    A second header row stands below a merged cell or has no label of its own. Only section
    names may stand between the header and the first data row.
    """
    if not first:
        raise _Reject("no header")
    start = 0
    for r in range(1, first):
        label, above = grid[r][columns[0]], grid[r - 1][columns[0]]
        if above and above is grid[r - 1][columns[1]]:
            above = None  # a title over several columns
        named = bool(label and label.text)
        others = [b for b in (grid[r][c] for c in columns[1:]) if b and b.text and b is not label]
        if named and not others and label is not above:
            start = start or r
            continue
        upper = [grid[r - 1][c] for c in columns[1:]]
        merged = any(a and a.text and a is b for a, b in zip(upper, upper[1:], strict=False))
        if start or (named and label is not above and (not merged or (above and above.text))):
            raise _Reject("text rows above the numbers")
    head = list(range(start or first))
    for r in head[:-1]:
        row = [grid[r][c] for c in columns]
        for a, b in [*zip(row[1:], row[2:], strict=False), *zip(row[2:], row[1:], strict=False)]:
            # A name in one cell beside an empty one may be meant for both.
            if a and b and a is not b and a.text and not b.text and row.count(a) == 1 and b.rows[-1] == a.rows[-1]:
                if grid[r + 1][columns[row.index(a)]] is not a:
                    raise _Reject("unclear group header")
    return head, start or first


def _look(box: _Box | None, fills: list[tuple]) -> tuple:
    """Font and background of a cell."""
    chars = [c for w in box.words for c in w["chars"]] if box else []
    if not box or not chars:
        return ()
    x, y = (box.x0 + box.x1) / 2, (box.top + box.bottom) / 2
    behind = [color for x0, top, x1, bottom, color in fills if x0 < x < x1 and top < y < bottom]
    font = Counter((c["fontname"], str(c.get("non_stroking_color"))) for c in chars).most_common(1)[0][0]
    return (*font, behind[-1] if behind else "")


def _box_value(box: _Box) -> str:
    """The text of a cell in a number column, if it holds one value."""
    found = [cell.text for line in box.lines for cell in line.cells]
    numbers = [text for text in found if _NUMBER.match(text)]
    if len(numbers) > 1 and not (len(numbers) == 2 and _only_shares(numbers[1:]) and not _only_shares(numbers[:1])):
        raise _Reject("several values in a cell")
    words = any(_HEADER_WORD.search(text) for text in found if text not in _NO_VALUE)
    if len(found) > max(len(numbers), 1) and (not words or any(text in _NO_VALUE for text in found)):
        raise _Reject("several values in a cell")
    if not words and not numbers and box.text not in _NO_VALUE and re.search(r"\d\s+\d", box.text):
        raise _Reject("several values in a cell")
    return box.text


def _names_columns(texts: list[str]) -> bool:
    """Whether these texts from number columns may be column names, as in a second header."""
    texts = [text for text in texts if text not in _NO_VALUE]
    if any(_RANGE.match(text) for text in texts):
        return True
    # Years and "<5" may stand in a header as well as in a row.
    if any(_NUMBER.match(text) and not _YEAR.match(text) and text[0] not in "<>≤≥" for text in texts):
        return False
    return any(_YEAR.match(text) or not _NUMBER.match(text) for text in texts)


def _check_row(row: list[_Box | None], numeric: list[int]) -> None:
    """Refuse a row that may be two rows or two columns without a line between them."""
    label = row[0]
    if label in row[numeric[0] :]:  # over the text columns it is a total
        raise _Reject("merged value")
    if any(cell.is_value for box in _distinct(row) for line in box.lines for cell in line.cells[1:]):
        raise _Reject("several values in a cell")
    if not label or len(label.lines) < 2:
        return
    values = [
        (box, line.y)
        for box in _distinct(row[j] for j in numeric)
        for line in box.lines[:1]
        if any(cell.is_value for cell in line.cells)
    ]
    if any(
        len(box.lines) > 1 and not _only_shares([line.cells[0].text for line in box.lines[1:]]) for box, _ in values
    ):
        raise _Reject("values on two lines")
    size = label.lines[0].cells[0].size
    ys = [y for _, y in values]
    if ys and max(ys) - min(ys) > 0.35 * size:
        raise _Reject("values on two lines")
    first, last = label.lines[0].y, label.lines[-1].y
    for box, y in values:
        # One value is set on the first line of its label, on the middle of it, or in the middle of the cell.
        if min(abs(y - m) for m in (first, (first + last) / 2, (box.top + box.bottom) / 2)) > 0.35 * size:
            raise _Reject("values on two lines")


def _check_column(boxes: list[_Box | None]) -> None:
    """Refuse a column whose numbers do not line up: it may be two columns in one."""
    cells = [box.lines[0].cells[0] for box in boxes if box and _is_plain_number(box)]
    size = max((cell.size for cell in cells), default=0)
    if cells and all(
        max(edge(c) for c in cells) - min(edge(c) for c in cells) > size
        for edge in (lambda c: c.x0, lambda c: c.x1, lambda c: (c.x0 + c.x1) / 2)
    ):
        raise _Reject("numbers do not line up")


def _may_be_labels(texts: list[str]) -> bool:
    """Whether a text column between numbers could name the rows of a second table."""
    texts = [text for text in texts if text and text not in _NO_VALUE]
    return bool(texts) and len(set(texts)) == len(texts) and all(_HEADER_WORD.search(text) for text in texts)


def _check_phrases(boxes: list[_Box]) -> None:
    """Refuse header text that runs over a line from one cell into the next."""
    words = sorted(((w, box) for box in boxes for w in box.words), key=lambda pair: pair[0]["x0"])
    for (a, left), (b, right) in zip(words, words[1:], strict=False):
        size = a["bottom"] - a["top"]
        if left is not right and abs(a["bottom"] - b["bottom"]) < 0.2 * size and b["x0"] - a["x1"] < 0.33 * size:
            raise _Reject("text crosses a line")


def _distinct(boxes) -> list[_Box]:
    return list({id(b): b for b in boxes if b and b.text}.values())


def _read_boxes(
    cells: list[tuple],
    words: list[dict],
    lines: list[_Line],
    others: list[tuple],
    page,
    number: int,
    before: _Drawn | None = None,
) -> _Drawn:
    """``before``: the table at the end of the page before, if this one may be the rest of it."""
    grid = _boxes(cells, words)
    x0 = min((b.x0 for row in grid for b in row if b), default=0.0)
    grid = _without_row_numbers(grid, known=before is not None)
    corners = {row[0].text for row in grid if row[0]}
    years = any(_YEAR_HEADER.fullmatch(text) for text in corners) or (
        before is not None and bool(_YEAR_HEADER.fullmatch(before.table.header[0]))
    )
    data = [r for r, row in enumerate(grid) if _is_data_row(row, years)]
    if not data:
        raise _TooSmall("too few rows")
    columns = _leaf_columns(grid, [grid[r] for r in data])
    if len(columns) < 2:
        raise _TooSmall("too few columns")
    several = {
        id(a) for above, below in zip(grid, grid[1:], strict=False) for a, b in zip(above, below, strict=True) if a is b
    }
    # A total without a name in the last row cannot be cited.
    while len(grid) - 1 > data[-1] and not any(b and b.text for b in grid[-1][: columns[1]]):
        grid = grid[:-1]

    def boxes(r: int) -> list[_Box | None]:
        return [grid[r][c] for c in columns]

    title = ""
    while len({id(b) for b in boxes(0)}) == 1 and data[0] > 0:
        title = f"{title} {grid[0][0].text}".strip()
        grid, data = grid[1:], [r - 1 for r in data]
    inside = bool(title)
    numeric = [
        j
        for j, c in enumerate(columns)
        if j
        and sum(_is_plain_number(grid[r][c]) for r in data)
        >= max(min(2, len(data)), 0.5 * sum(bool(grid[r][c] and grid[r][c].text) for r in data))
    ]
    edges = [(grid[data[0]][c].x0, grid[data[0]][c].x1) if grid[data[0]][c] else (0.0, 0.0) for c in columns]
    follows = before is not None
    if before and not (
        data[0] == 0
        and not inside
        and len(edges) == len(before.edges)
        and all(abs(a - b) < 3 for e, f in zip(edges, before.edges, strict=True) for a, b in zip(e, f, strict=True))
        and set(numeric) <= set(before.numeric)
    ):
        before = None
    if before:
        numeric = before.numeric
    if not numeric:
        raise _TooSmall("no number column")
    head, start = _rows_above(grid, data[0], columns) if not before else ([], 0)
    if head and any(b and b.rows[-1] >= grid[start][0].rows[0] for b in boxes(head[-1]) if grid[start][0]):
        raise _Reject("no header")  # a cell reaches from the first row into the others
    header: list[list[str]] = []
    for j, box in enumerate(data_row := boxes(data[0])):
        parts: list[str] = []
        strips = range(columns[j], columns[j + 1] if j + 1 < len(columns) else len(grid[0]))
        for above in _distinct(grid[r][c] for r in head for c in strips):
            if box and _overlap(above.x0, above.x1, box.x0, box.x1) < 0.5 * min(above.x1 - above.x0, box.x1 - box.x0):
                raise _Reject("header cell between columns")
            if above.x0 < data_row[0].x1 - 3 and above.x1 > data_row[0].x1 + 3:
                title = title or above.text
            elif j in numeric and _is_plain_number(above):
                raise _Reject("numbers in the header")
            elif j in numeric and above.text in _NO_VALUE:
                raise _Reject("text rows above the numbers")
            else:
                parts.append(above.text)
        header.append(parts)
    if any(
        b.x0 - a.x1 > 1.5 * a.size
        for j in numeric
        for box in _distinct(grid[r][columns[j]] for r in head)
        for line in box.lines
        for a, b in zip(line.cells, line.cells[1:], strict=False)
    ):
        raise _Reject("header cell between columns")
    for r in head:
        _check_phrases(_distinct(grid[r]))
    for r in data:
        _check_row(boxes(r), numeric)
    for j in range(1, len(columns)):
        column = [grid[r][columns[j]] for r in data]
        if j in numeric:
            _check_column(column[:-1] if len(column) > 2 else column)  # a total may be set differently
        elif numeric[0] < j < numeric[-1] and _may_be_labels([box.text if box else "" for box in column]):
            raise _Reject("text column between values")
    names = [" ".join(parts) for parts in header] if not before else before.table.header
    if any(not names[j] for j in numeric):
        raise _Reject("missing column header")
    if len({names[j] for j in numeric}) < len(numeric):
        raise _Reject("repeated column headers")
    x1 = max(b.x1 for row in grid for b in row if b)
    top = min(b.top for row in grid for b in row if b)
    bottom = max(b.bottom for row in grid for b in row if b)
    fills = [
        (f["x0"], f["top"], f["x1"], f["bottom"], str(f.get("non_stroking_color")))
        for f in page.rects
        if f.get("fill") and _overlap(f["x0"], f["x1"], x0, x1) > 0 and _overlap(f["top"], f["bottom"], top, bottom) > 0
    ]

    def looks(r: int) -> list[tuple]:
        return [_look(grid[r][columns[j]], fills) for j in numeric]

    rows_look = [looks(r) for r in data]
    alike = min((rows_look.count(looks(r)) for r in head), default=0)
    corner = grid[head[-1]][columns[0]] if head else None
    named = bool(corner and corner.text) or follows  # an empty corner marks a header, or the rest of a cut row
    if alike > len(data) / 3 and named and head:  # a total may look like the header
        raise _Reject("header looks like a row")
    header_looks = [looks(r) for r in head] if not before else before.header_looks
    marked = [look for look in header_looks if rows_look.count(look) <= len(data) / 3]
    sections = [r for r in range(start, len(grid)) if len(_distinct(boxes(r))) == 1]
    if any(looks(r) in marked for r in range(start, data[-1]) if r not in sections):
        raise _Reject("second header")  # or a subtotal with the same shading

    body: list[list[str]] = []
    shared_value = False
    for r in range(start, len(grid)):
        row = boxes(r)
        found = _distinct(row)
        spread = len(found) == 1 and any(len(line.cells) > 1 for line in found[0].lines)
        values = [row[j].text for j in numeric if row[j] and row[j] is not row[0] and row[j].text]
        unnamed = not values and any(b is not row[0] for b in found)
        if spread or (r < data[-1] and (unnamed or _names_columns(values))):
            raise _Reject("second header")
        if (
            len(found) == 1
            and r + 1 in data
            and (following := grid[r + 1][columns[0]])
            and following.text[:1].islower()
        ):
            raise _Reject("label on two lines")
        if all(b is row[0] for b in row):
            body.append([row[0].text] + [""] * (len(columns) - 1))
            continue
        texts: list[str] = []
        for j, box in enumerate(row):
            if not box or (j and box is row[j - 1]):
                texts.append("")
                continue
            if j in numeric and box.text:
                if j + 1 < len(row) and box is row[j + 1]:
                    raise _Reject("merged value")
                value = _box_value(box)
                shared = id(box) in several
                shared_value = shared_value or shared
                texts.append("" if shared else value)  # one value for several rows is no value of either
            else:
                texts.append(box.text)
        body.append(texts)
    beside = 0
    for line in lines:
        if top < line.y < bottom and any(_overlap(c.x0, c.x1, x0, x1) > 0 for c in line.cells):
            beside += any(
                len(c.text) <= 25
                and not any(a < (c.x0 + c.x1) / 2 < b and t < line.y < u for a, t, b, u in others)
                and (x0 - NEIGHBOUR_GAP < c.x1 <= x0 or x1 <= c.x0 < x1 + NEIGHBOUR_GAP)
                for c in line.cells
            )
    if beside >= 0.5 * len(data):
        raise _Reject("neighbouring column")
    above = [
        i
        for i, line in enumerate(lines)
        if line.bottom <= top + 2 and any(_overlap(c.x0, c.x1, x0, x1) > 0 for c in line.cells)
    ]
    if before:
        title = before.table.title
    elif above and not inside:
        i = above[-1]
        near = [c for c in lines[i].cells if _overlap(c.x0, c.x1, x0, x1) > 0]
        pitch = (bottom - grid[data[0]][columns[0]].top) / (len(grid) - data[0])
        if top - lines[i].bottom < max(2.2 * near[0].size, pitch):
            if len(near) == 1:
                if not _CAPTION.match(_title(lines, i, near[0])):
                    _check_title(near[0], [[b.x0, b.x1] for b in _distinct(boxes(data[0]))])
            if len(near) == 1 or _CAPTION.match(near[0].text):
                title = title or (_title(lines, i, near[0]) if len(near) == 1 else " ".join(c.text for c in near))
            else:
                raise _Reject("text above the cells")
    _check(names, title, body, numeric[0], drawn=True, years=years)
    table = PdfTable(number, title, names, body, (round(x0, 1), round(top, 1), round(x1, 1), round(bottom, 1)))
    single = [boxes(r) for r in [*head, *data]]
    # A group name inside the header cells of its columns moves the text of some of them up.
    middles = [(b.lines[0].y + b.lines[-1].y) / 2 for b in _distinct(b for r in head for b in boxes(r))]
    plain = (
        (len(head) == 1 and max(middles) - min(middles) < 3 or (before is not None and before.plain))
        and all(len({id(b) for b in row}) == len(row) for row in single)
        and not any(
            a is b
            for above, below in zip(single, single[1:], strict=False)
            for a, b in zip(above, below, strict=True)
            if a
        )
    )
    short = len(data) < MIN_ROWS and not before
    return _Drawn(table, plain, edges, numeric, header_looks, bool(sections), short, shared_value)


def _too_many_crossings(page) -> bool:
    if len(page.edges) > MAX_PAGE_EDGES:
        return True
    across = {(round(e["top"]), round(e["x0"]), round(e["x1"])) for e in page.edges if e["orientation"] == "h"}
    down = {(round(e["x0"]), round(e["top"]), round(e["bottom"])) for e in page.edges if e["orientation"] == "v"}
    if len(across) * len(down) > 100 * MAX_CROSSINGS:
        return True
    crossings = {
        (x, y)
        for y, x0, x1 in across
        for x, top, bottom in down
        if x0 - 3 <= x <= x1 + 3 and top - 3 <= y <= bottom + 3
    }
    return len(crossings) > MAX_CROSSINGS


def _text_shading(page) -> set[int]:
    """Ids of filled boxes behind the text of a cell, a little inside the borders of that cell."""
    filled = [f for f in page.rects if f.get("fill") and f["x1"] - f["x0"] > 4 and f["bottom"] - f["top"] > 4]
    # (left side, right side, top, bottom) of everything that can be the border of a cell
    borders = [(f["x0"], f["x1"], f["top"], f["bottom"]) for f in filled]
    borders += [
        (e["x0"], e["x0"], e["top"], e["bottom"])
        for e in page.lines + page.rects
        if e["x1"] - e["x0"] < 2 and e["bottom"] - e["top"] > 4
    ]
    borders += [(x, x, e["top"], e["bottom"]) for e in page.rects if not e.get("fill") for x in (e["x0"], e["x1"])]
    if len(filled) * len(borders) > MAX_SHADING_PAIRS:
        return set()
    borders.sort()
    lefts = [b[0] for b in borders]
    by_right = sorted(borders, key=lambda b: b[1])
    rights = [b[1] for b in by_right]
    found = set()
    for f in filled:
        y = (f["top"] + f["bottom"]) / 2
        near = borders[bisect.bisect_left(lefts, f["x0"] - 10) : bisect.bisect(lefts, f["x0"] - 1)]
        left = any(top < y < bottom and (x1 - x0 < 2 or x1 > f["x1"]) for x0, x1, top, bottom in near)
        if not left:
            continue
        near = by_right[bisect.bisect_left(rights, f["x1"] + 1) : bisect.bisect(rights, f["x1"] + 10)]
        if any(top < y < bottom and (x1 - x0 < 2 or x0 < f["x0"]) for x0, x1, top, bottom in near):
            found.add(id(f))
    return found


def _continues(last: _Drawn | None, before: _PageEnd, lines: list[_Line], top: float) -> _Drawn | None:
    """The last table of the page before, when nothing but page headers and footers lies between."""

    def furniture(line: _Line) -> tuple[str, int]:
        texts = ["#" if re.fullmatch(r"\d+", cell.text) else _PAGE_NUMBER.sub("#", cell.text) for cell in line.cells]
        return " ".join(texts), round(line.y / 3)

    if not last or last.sections:
        return None
    there, here = {furniture(line) for line in before.lines}, {furniture(line) for line in lines}
    repeated = {(text, y + d) for text, y in there & here for d in (-1, 0, 1)}
    repeated |= {(text, y) for text, y in there | here if text.strip(" |-–") == "#"}  # page numbers
    between = [furniture(line) for line in before.lines if line.y > last.table.bbox[3]]
    between += [furniture(line) for line in lines if line.y < top]
    return last if all(line in repeated for line in between) else None


def _drawn_tables(
    page, words: list[dict], lines: list[_Line], number: int, before: _PageEnd | None = None
) -> tuple[list[_Drawn], Counter, list[tuple]]:
    """Tables, reasons for refused ones, and areas that may be the cut rest of an earlier table."""
    cut: list[tuple] = []
    tables: list[_Drawn] = []
    rejected: Counter = Counter()
    shading = _text_shading(page) if len(page.rects) <= MAX_SHADED_BOXES else set()
    cells = page.filter(lambda o: id(o) not in shading) if shading else page
    if _too_many_crossings(cells):
        rejected["too many lines"] += 1
        return tables, rejected, cut
    drawn = cells.find_tables()
    for found in drawn:
        others = [other.bbox for other in drawn if other is not found]
        last = _continues(before.last, before, lines, found.bbox[1]) if before else None
        try:
            tables.append(_read_boxes(found.cells, words, lines, others, page, number, last))
        except _TooSmall:
            continue
        except _Reject as reason:
            rejected[str(reason)] += 1
            if last and str(reason) == "header looks like a row":
                cut.append(found.bbox)
    return tables, rejected, cut


def _facts(table: PdfTable) -> Counter:
    """(row label, column header, value) of every number, without spaces and signs in the names."""

    def name(text: str) -> str:
        return re.sub(r"[^\w<>≤≥+%-]", "", text)

    return Counter(
        (name(row[0]), name(header), value)
        for row in table.rows
        for header, value in zip(table.header[1:], row[1:], strict=True)
        if _NUMBER.match(value)
    )


# --- public interface ------------------------------------------------------------


def read_page(page, number: int, before: _PageEnd | None = None) -> tuple[list[PdfTable], Counter]:
    """Tables of one pdfplumber page, and the reasons for rejected candidates.

    ``before`` holds the end of the page before and is replaced by the end of this one.
    """
    lines, rules, words = _page_layout(page)
    tables: list[PdfTable] = []
    rejected: Counter = Counter()
    refused: list[tuple[float, float, float, float]] = []
    doubtful: list[tuple[str, tuple[float, float, float, float]]] = []
    for rows, values in _candidates(lines):
        for part in _split_at_headers(lines, rows, values):
            box = (values[0][0], lines[part[0]].top, values[-1][1], lines[part[-1]].bottom)
            try:
                tables.append(_read_rows(lines, rules, part, values, number))
            except _TooSmall:
                continue
            except _Reject as reason:
                rejected[str(reason)] += 1
                refused.append(box)
                if str(reason) in _LASTING_DOUBTS:
                    doubtful.append((str(reason), box))

    def touches(a, b) -> bool:
        return _overlap(a[0], a[2], b[0], b[2]) > 0 and _overlap(a[1], a[3], b[1], b[3]) > 0

    # Two readings of the same area cannot both be trusted.
    kept = []
    for table in tables:
        if any(touches(table.bbox, box) for box in refused) or any(
            touches(table.bbox, other.bbox) for other in tables if other is not table
        ):
            rejected["overlapping candidates"] += 1
        else:
            kept.append(table)
    # Drawn cells settle what alignment alone cannot. Where both readings exist, one must hold
    # all numbers of the other in the same place; that one is returned.
    drawn, refused_cells, cut = _drawn_tables(page, words, lines, number, before)
    kept = [table for table in kept if not any(touches(table.bbox, box) for box in cut)]
    trusted: list[_Drawn] = []
    for reading in drawn:
        table = reading.table
        same = [other for other in kept if touches(table.bbox, other.bbox)]
        settled = _SETTLED_BY_GRID if reading.plain else set()
        if any(touches(table.bbox, box) for reason, box in doubtful if reason not in settled):
            rejected["unsettled doubt"] += 1
        elif reading.short:
            trusted += [reading] if not same else []
        elif not same:
            kept.append(table)
        elif len(same) == 1 and (
            _facts(same[0]) <= _facts(table) or (reading.shared and _facts(table) <= _facts(same[0]))
        ):
            kept[kept.index(same[0])] = table
        elif len(same) > 1 or not _facts(table) <= _facts(same[0]):
            kept = [other for other in kept if other not in same]
            rejected["readings differ"] += 1
    rejected += refused_cells
    kept.sort(key=lambda t: (t.bbox[1], t.bbox[0]))
    if before:
        before.lines = lines
        trusted += [reading for reading in drawn if any(reading.table is table for table in kept)]
        before.last = max(trusted, key=lambda reading: reading.table.bbox[3], default=None)
    return kept, rejected


def _is_scan(page) -> bool:
    """A page image with a text layer from character recognition, which misreads digits."""
    area = page.width * page.height
    return not page.rects and any(i["width"] * i["height"] > 0.8 * area for i in page.images)


def extract_tables(data: bytes) -> TableResult:
    """Read all tables of a PDF. A page that fails is skipped, not fatal.

    Raises ValueError when the file cannot be opened (damaged, empty or encrypted).

    The limits below apply after a page has been parsed, so a hostile file can still cost
    much time and memory: call this in a separate process with a time and memory limit.
    """
    import pdfplumber
    from pdfplumber.utils.exceptions import PdfminerException

    result = TableResult()
    try:
        document = pdfplumber.open(io.BytesIO(data))
    except PdfminerException as exc:
        raise ValueError("unreadable PDF") from exc
    with document as pdf:
        before = _PageEnd()
        for number, page in enumerate(pdf.pages, start=1):
            try:
                shapes = len(page.rects) + len(page.lines) + len(page.curves)
                if len(page.chars) > MAX_PAGE_CHARS or shapes > MAX_PAGE_SHAPES or _is_scan(page):
                    result.skipped_pages.append(number)
                    before = _PageEnd()
                    continue
                tables, rejected = read_page(page, number, before)
                result.tables += tables
                result.rejected += rejected
            except Exception as exc:  # malformed page content
                logger.warning("Table reading failed on page %d: %s", number, type(exc).__name__)
                result.skipped_pages.append(number)
                before = _PageEnd()
            finally:
                page.close()
    return result


def _storable(text: str) -> str:
    """Text without the half characters that a broken font table can produce."""
    return text.encode("utf-8", "replace").decode("utf-8").replace("\0", "")


def main() -> int:
    """Read a PDF from stdin and print its tables as JSON; exit code 2 for an unreadable PDF.

    Run as a file (``python -I pdf_tables.py``) this imports nothing from the project, so
    PDFs from outside are parsed in a process that did not load configuration or secrets.
    """
    try:
        result = extract_tables(sys.stdin.buffer.read())
    except ValueError:
        return 2
    json.dump(
        {
            "tables": [
                {
                    "page": table.page,
                    "title": _storable(table.title),
                    "header": [_storable(h) for h in table.header],
                    "rows": [[_storable(cell) for cell in row] for row in table.rows],
                }
                for table in result.tables
            ],
            "rejected": dict(result.rejected),
            "skipped_pages": result.skipped_pages,
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
