"""
sightline_read.tables — tables read from report PDFs, for reading and for checking claims.

Backs the `get_report_tables` MCP tool and the `table_id` citations of `verify_claims`.
The tables come from `report_tables`, filled by scripts/ingest_tables.py. Read-only,
deterministic, no model.

In a stored table the first cell of a row is its label and every other cell belongs to
the column header at the same position, so a figure can be checked against the row and
the column a claim names, which flattened passage text does not allow.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass

from sightline_read import claim_context, corpus
from sightline_read.response import clean_url, sanitize_passage, sanitize_text

MAX_TABLES = 20
MAX_LABEL_CHARS = 200
QUERY_MAX_CHARS = 300

_WORD = re.compile(r"\w+")
# "Phase 3+" and "<5" are other labels than "Phase 3" and "5".
_LABEL_TOKEN = re.compile(r"\w+|[+<>≥≤%]")
_PARENTHESES = re.compile(r"\([^()]*\)|\[[^\[\]]*\]")
_TOTAL_WORDS = frozenset({"total", "totals", "subtotal", "overall", "all", "sum", "toplam"})
# "Sudan" in "South Sudan" names another place, so a label next to one of these is not a mention of it.
_NAME_CHANGERS = frozenset(
    """
    north south east west northern southern eastern western northeast northwest southeast southwest
    northeastern northwestern southeastern southwestern central rural urban greater upper lower new non other
    """.split()
)
# Sex-disaggregated tables use "Female" and "Male" as often as "Women" and "Men" (stemmed forms).
_SEXES = {
    **dict.fromkeys(("female", "women", "woman", "girl", "femme", "fille", "mujer", "mujere"), "female"),
    **dict.fromkeys(("male", "men", "man", "boy", "homme", "garcon", "hombre"), "male"),
}
# The sex words that claim_context reads itself, figure by figure.
_CONTEXT_SEX_WORDS = frozenset({"women", "woman", "men", "girl", "boy"})


# ── Reading ─────────────────────────────────────────────────────────────────


def _clean(text) -> str:
    return " ".join(sanitize_passage(text).split())


def _load(row: sqlite3.Row) -> dict | None:
    """A stored table with its markup neutralised, or None when the stored value is damaged."""
    try:
        header = [_clean(cell) for cell in json.loads(row["header"])]
        rows = [[_clean(cell) for cell in cells] for cells in json.loads(row["rows"])]
    except (ValueError, TypeError):
        return None
    if not header or not rows or not all(rows):
        return None
    return {
        "table_id": row["table_id"],
        "report_id": row["report_id"],
        "page": row["page"],
        "title": _clean(row["title"])[:300],
        "header": header,
        "rows": rows,
    }


def _words(text: str) -> list[str]:
    return [claim_context.stem(claim_context.fold(word)) for word in _WORD.findall(text)]


def _matching(tables: list[dict], query: str) -> tuple[list[dict], str]:
    """Tables that contain every query word, or else those with the most query words first."""
    wanted = {word for word in _words(query) if word not in corpus.STOPWORDS} or set(_words(query))
    scored = []
    for table in tables:
        cells = [table["title"], *table["header"], *(cell for row in table["rows"] for cell in row)]
        scored.append((len(wanted & set(_words(" ".join(cells)))), table))
    if wanted and any(count == len(wanted) for count, _ in scored):
        return [table for count, table in scored if count == len(wanted)], "all_terms"
    found = [pair for pair in scored if pair[0]]
    found.sort(key=lambda pair: -pair[0])
    return [table for _, table in found], "any_term" if found else ""


def report_tables(report_id: int, *, query: str = "", page: int = 0, offset: int = 0, limit: int = 10) -> dict | None:
    """The stored tables of one report in document order, optionally those of one page or matching a query.

    Returns None when the corpus is unavailable, the report is unknown, or it is a manual
    upload without an http(s) url. `scan` is the state of the table reading for this report:
    a table_scans status, or "not_read" when the report was not looked at.
    """
    limit = max(1, min(int(limit or 10), MAX_TABLES))
    offset = max(0, int(offset or 0))
    try:
        conn = corpus.connect(readonly=True)
    except sqlite3.OperationalError:
        return None
    try:
        report = conn.execute(
            "SELECT report_id, title, url, date FROM reports WHERE report_id = ? AND url LIKE 'http%'",
            (int(report_id),),
        ).fetchone()
        if report is None:
            return None
        scan = "not_read"
        tables: list[dict] = []
        try:
            row = conn.execute("SELECT status FROM table_scans WHERE report_id = ?", (int(report_id),)).fetchone()
            scan = row["status"] if row else scan
            stored = conn.execute(
                "SELECT * FROM report_tables WHERE report_id = ? ORDER BY position", (int(report_id),)
            )
            tables = [table for table in map(_load, stored) if table is not None]
        except sqlite3.OperationalError:
            pass  # a corpus built before the tables existed
    except (sqlite3.OperationalError, OverflowError):
        return None
    finally:
        conn.close()
    stored_total = len(tables)
    if page:
        tables = [table for table in tables if table["page"] == page]
    match = ""
    if query.strip():
        tables, match = _matching(tables, query[:QUERY_MAX_CHARS])
    url = clean_url(report["url"])
    return {
        "report": {
            "report_id": report["report_id"],
            "title": sanitize_text(report["title"]),
            "url": url,
            "published_at": (report["date"] or "")[:10],
        },
        "items": [{**table, "row_count": len(table["rows"]), "url": url} for table in tables[offset : offset + limit]],
        "total": len(tables),
        "tables_in_report": stored_total,
        "scan": scan,
        "match": match,
    }


def count_tables(report_id: int) -> int:
    """Stored tables of a report; 0 when there are none or the corpus has no table store."""
    try:
        conn = corpus.connect(readonly=True)
    except sqlite3.OperationalError:
        return 0
    try:
        row = conn.execute("SELECT COUNT(*) FROM report_tables WHERE report_id = ?", (int(report_id),)).fetchone()
        return int(row[0])
    except (sqlite3.OperationalError, OverflowError):
        return 0
    finally:
        conn.close()


def table_by_id(conn: sqlite3.Connection, table_id: int) -> dict | None:
    """One stored table with the url, title and date of its report (``report``), or None."""
    row = conn.execute(
        "SELECT t.*, r.url AS report_url, r.title AS report_title, r.date AS report_date "
        "FROM report_tables t JOIN reports r ON r.report_id = t.report_id "
        "WHERE t.table_id = ? AND r.url LIKE 'http%'",
        (table_id,),
    ).fetchone()
    table = _load(row) if row is not None else None
    if table is None:
        return None
    report = {
        "report_id": row["report_id"],
        "url": row["report_url"],
        "title": row["report_title"],
        "date": row["report_date"],
    }
    return {**table, "report": report}


# ── Rows and columns a claim names ──────────────────────────────────────────


def _label_words(label: str) -> list[str]:
    """The words that name a row or column; notes in brackets do not count unless they are all there is."""
    return _words(_PARENTHESES.sub(" ", label)) or _words(label)


def _tokens(label: str) -> tuple[str, ...]:
    return tuple(claim_context.stem(claim_context.fold(token)) for token in _LABEL_TOKEN.findall(label))


def find_label(labels: list[str], wanted: str) -> set[int]:
    """Positions of the one label that a caller gives, or an empty set when it is unknown or unclear.

    The words must be the same; only a note in brackets may be left out. Several positions
    come back when the table repeats the label. A part of a label is not accepted:
    "Vaccinated" is not "Not vaccinated" and "Sudan" is not "South Sudan".
    """
    plain = " ".join(wanted.split()).casefold()
    same = {i for i, label in enumerate(labels) if plain and " ".join(label.split()).casefold() == plain}
    words = _tokens(wanted)
    if same or not words:
        return same
    same = {i for i, label in enumerate(labels) if _tokens(label) == words}
    if same:
        return same
    without_notes = {i for i, label in enumerate(labels) if _tokens(_PARENTHESES.sub(" ", label)) == words}
    return without_notes if len({_tokens(labels[i]) for i in without_notes}) == 1 else set()


def similar_labels(labels: list[str], wanted: str, limit: int = 5) -> list[str]:
    """Labels that share the most words with the wanted one, for an error message."""
    words = set(_words(wanted))
    ranked = sorted(dict.fromkeys(labels), key=lambda label: -len(words & set(_words(label))))
    return [label[:80] for label in ranked[:limit]]


def named_labels(labels: list[str], claim_words: list[str]) -> set[int]:
    """Positions of the labels that a claim's wording names in full.

    A label inside a longer label that is named too ("Sudan" in "South Sudan") does not count.
    """
    positions: dict[tuple[str, ...], set[int]] = {}
    for i, label in enumerate(labels):
        for words in {tuple(_words(label)), tuple(_label_words(label))}:
            if any(len(word) > 2 and not word.isdigit() and word not in corpus.STOPWORDS for word in words):
                positions.setdefault(words, set()).add(i)
    spans = [
        (start, start + size)
        for size in {len(words) for words in positions}
        for start in range(len(claim_words) - size + 1)
        if tuple(claim_words[start : start + size]) in positions
        and not (start and claim_words[start - 1] in _NAME_CHANGERS)
    ]
    named: set[int] = set()
    reached = -1
    for start, end in sorted(spans, key=lambda span: (span[0], -span[1])):
        if end > reached:  # otherwise a longer label covers this one
            named |= positions[tuple(claim_words[start:end])]
            reached = end
    return named


def claim_words(text: str) -> list[str]:
    return _words(text)


def is_total(label: str) -> bool:
    return any(word in _TOTAL_WORDS for word in _WORD.findall(claim_context.fold(label)))


# ── Agreement of one cell with a claim ──────────────────────────────────────


@dataclass(frozen=True)
class Axis:
    """The rows (or columns) a claim gives in its own field and those it names in its text."""

    given: frozenset[int]
    named: frozenset[int]

    @property
    def cited(self) -> frozenset[int]:
        return self.given or self.named


@dataclass(frozen=True)
class Cited:
    """What a claim says about its place in a table."""

    rows: Axis
    columns: Axis
    single_figure: bool
    words: frozenset[str] = frozenset()


def _cell_side(table: dict, row: int, column: int) -> claim_context.PassageSide:
    """The words and groups that describe a cell; kept with the table, since many claims can read it."""
    sides = table.setdefault("sides", {})
    if (row, column) not in sides:
        label, header = table["rows"][row][0], table["header"][column]
        sides[row, column] = claim_context.PassageSide(
            basis="table_cell",
            members=claim_context.label_members(f"{label} | {header}"),
            stems=frozenset(_words(f"{label} {header} {table['title']}")),
        )
    return sides[row, column]


def _one_sex(words) -> str:
    """The sex that the words name, or "" when they name none or both."""
    sexes = {_SEXES[word] for word in words if word in _SEXES}
    return sexes.pop() if len(sexes) == 1 else ""


def _column_words(table: dict, column: int) -> frozenset[str]:
    """Words that only the headers of the other value columns have."""
    known = table.setdefault("column_words", {})
    if column not in known:
        others = {word for i, header in enumerate(table["header"]) if i not in (0, column) for word in _words(header)}
        own = set(_words(f"{table['header'][column]} {table['header'][0]} {table['title']}"))
        known[column] = frozenset(
            word for word in others - own if len(word) > 2 and not word.isdigit() and word not in corpus.STOPWORDS
        )
    return known[column]


def cell_context(
    table: dict, row: int, column: int, side: claim_context.ClaimSide, cited: Cited
) -> claim_context.ContextResult:
    """Whether the row and column of a cell are the ones the claim is about.

    Another row or column than the claim gives is a conflict. The names in the text are
    compared too, but only a claim with one figure can conflict with them: with several
    figures the names may belong to another one, so the result is weak. It is also weak when
    the claim does not say which row it means, when the table repeats the given label, or when
    the claim uses a word that only the header of another column has.
    """
    label, header = table["rows"][row][0], table["header"][column]
    base = claim_context.compare(side, _cell_side(table, row, column))
    conflicts = list(base.conflicts)
    weak = ""
    row_labels = [cells[0] for cells in table["rows"]]
    for kind, axis, labels, position, shown in (
        ("row", cited.rows, row_labels, row, label),
        ("column", cited.columns, table["header"], column, header),
    ):
        source = f'{kind} "{shown[:MAX_LABEL_CHARS]}"'
        if axis.given and position not in axis.given:
            conflicts.append((_names(labels, axis.given, kind), source))
        elif axis.named and position not in axis.named:
            if cited.single_figure and not (kind == "row" and is_total(label)):
                conflicts.append((_names(labels, axis.named, kind), source))
            else:
                weak = weak or f"the claim names another {kind} than the one of this figure"
        elif len(axis.given) > 1:
            weak = weak or f"several {kind}s of the table have this label"
    # The group read for this figure alone comes first; the words of the whole claim are the fallback.
    figure_sex = _one_sex(word for group, member in side.qualifiers if group == "sex_age" for word in _words(member))
    claim_sex, cell_sex = figure_sex or _one_sex(cited.words), _one_sex(_words(f"{label} {header}"))
    if claim_sex and cell_sex and claim_sex != cell_sex and not base.conflicts:
        # "500 females and 600 men": only "men" was read for the figures, so it may not belong to the 500.
        own_sex_unread = any(_SEXES.get(word) == cell_sex for word in cited.words - _CONTEXT_SEX_WORDS)
        if (figure_sex or cited.single_figure) and not own_sex_unread:
            conflicts.append((claim_sex, cell_sex))
        else:
            weak = weak or "the claim names another sex than the one of this figure"
    if not weak and (cited.words & _column_words(table, column)) - set(_words(label)):
        weak = "the claim uses a word from the header of another column"
    if not weak and not cited.rows.given and len(row_labels) > 1:
        if len({_tokens(row_labels[i]) for i in cited.rows.named}) > 1:
            weak = "the claim names several rows; pass row to check which one the figure belongs to"
        elif row not in cited.rows.named:
            weak = "the claim does not name the row of this figure"

    status, reason = base.status, base.reason
    if conflicts:
        status, reason = "conflicting", ""
    elif weak:
        status, reason = "weak", weak
    elif cited.rows.given and cited.columns.given:
        status, reason = "consistent", ""
    return claim_context.ContextResult(
        status, "table_cell", base.terms_found, base.terms_missing, tuple(conflicts), reason
    )


def _names(labels: list[str], positions: frozenset[int], kind: str) -> str:
    named = list(dict.fromkeys(labels[i][:80] for i in sorted(positions)))
    return f"{kind} " + ", ".join(f'"{label}"' for label in named[:3])
