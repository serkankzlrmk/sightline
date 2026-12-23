"""
ReliefWeb SQLite Database Manager
RAG-ready storage for humanitarian reports with deduplication and chunking.

Schema:
  reports  → one row per unique report (dedup key: report_id)
  chunks   → text chunks for vector embedding later (source: pdf or html)
"""

import json
import logging
import re
import sqlite3
from bisect import bisect_right
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# ============================================================================
# CONFIGURATION
# ============================================================================
DEFAULT_DB_PATH = "reliefweb.db"
CHUNK_SIZE = 800  # characters per chunk
CHUNK_OVERLAP = 150  # overlap between consecutive chunks
NORMALISE_NEWLINES_RE = re.compile(r"\n{3,}")


# ============================================================================
# DATABASE MANAGER
# ============================================================================


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """Add a column to an existing table; no-op if it is already there."""
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column in columns:
        return
    try:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    except sqlite3.OperationalError as e:
        # Another process may have added it between the check and the ALTER.
        if "duplicate column name" not in str(e):
            raise


class DatabaseManager:
    """
    SQLite-backed store for ReliefWeb reports.
    Designed for later migration to a vector database (ChromaDB, Qdrant, Pinecone).

    Two tables:
      reports - full metadata, one row per report (unique on report_id)
      chunks  - text fragments with metadata header, ready for embedding

    Thread safety: Each operation opens its own connection with WAL mode.
    This avoids "database is locked" errors under concurrent access.
    """

    def __init__(self, db_path: str = DEFAULT_DB_PATH):
        self.db_path = db_path
        # Ensure DB and tables exist on init
        conn = self._connect()
        try:
            self._create_tables(conn)
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        """Open a new connection with WAL mode and Row factory."""
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _create_tables(self, conn: sqlite3.Connection):
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS reports (
                report_id     INTEGER PRIMARY KEY,
                title         TEXT    NOT NULL,
                date          TEXT,
                source        TEXT,
                url           TEXT,
                countries     TEXT,   -- JSON array of country names
                themes        TEXT,   -- JSON array of theme names
                format_type   TEXT,
                language      TEXT,
                has_pdf       INTEGER DEFAULT 0,
                has_content   INTEGER DEFAULT 0,
                pdf_pages     INTEGER DEFAULT 0,
                total_chunks  INTEGER DEFAULT 0,
                ingested_at   TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS chunks (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id     INTEGER NOT NULL,
                chunk_index   INTEGER NOT NULL,
                source_type   TEXT    NOT NULL,  -- 'pdf' | 'html'
                content       TEXT    NOT NULL,
                char_count    INTEGER,
                page_start    INTEGER,  -- 1-based PDF page range; NULL for HTML
                page_end      INTEGER,
                FOREIGN KEY (report_id) REFERENCES reports(report_id),
                UNIQUE (report_id, chunk_index)
            );

            CREATE INDEX IF NOT EXISTS idx_chunks_report_id ON chunks(report_id);
            CREATE INDEX IF NOT EXISTS idx_reports_date ON reports(date);
            CREATE INDEX IF NOT EXISTS idx_reports_source ON reports(source);

            CREATE TABLE IF NOT EXISTS document_pages (
                page_id          TEXT PRIMARY KEY,
                report_id        INTEGER NOT NULL,
                page_number      INTEGER NOT NULL,
                text_char_count  INTEGER DEFAULT 0,
                visual_density   REAL DEFAULT 0,
                page_type        TEXT DEFAULT 'unknown',
                processing_state TEXT DEFAULT 'pending',
                pipeline_version TEXT,
                UNIQUE (report_id, page_number)
            );

            CREATE TABLE IF NOT EXISTS visual_units (
                unit_id            TEXT PRIMARY KEY,
                report_id          INTEGER NOT NULL,
                page_number        INTEGER NOT NULL,
                visual_type        TEXT NOT NULL,
                caption            TEXT NOT NULL,
                asset_key          TEXT,
                relevance          REAL DEFAULT 0,
                is_decorative      INTEGER DEFAULT 0,
                index_for_retrieval INTEGER DEFAULT 1,
                pipeline_version   TEXT NOT NULL,
                checksum           TEXT,
                created_at         TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_visual_units_report ON visual_units(report_id);
            CREATE INDEX IF NOT EXISTS idx_visual_units_type ON visual_units(visual_type);

            CREATE TABLE IF NOT EXISTS report_tables (
                table_id    INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id   INTEGER NOT NULL,
                position    INTEGER NOT NULL,  -- order in the report, from 0
                page        INTEGER NOT NULL,  -- 1-based PDF page
                title       TEXT    NOT NULL,  -- empty when none was found
                header      TEXT    NOT NULL,  -- JSON array of column headers
                rows        TEXT    NOT NULL,  -- JSON array of rows; the first cell is the label
                row_count   INTEGER NOT NULL,
                UNIQUE (report_id, position)
            );

            CREATE TABLE IF NOT EXISTS table_scans (
                report_id      INTEGER PRIMARY KEY,
                status         TEXT    NOT NULL,  -- see reliefweb_api/table_store.py
                reader_version INTEGER NOT NULL,
                attempts       INTEGER NOT NULL DEFAULT 1,
                tables         INTEGER NOT NULL DEFAULT 0,
                rejected       TEXT    NOT NULL DEFAULT '{}',  -- JSON: reason -> count
                skipped_pages  INTEGER NOT NULL DEFAULT 0,
                scanned_at     TEXT    NOT NULL
            );
        """)
        _add_column_if_missing(conn, "reports", "source_object_key", "TEXT")
        _add_column_if_missing(conn, "chunks", "page_start", "INTEGER")
        _add_column_if_missing(conn, "chunks", "page_end", "INTEGER")
        conn.commit()

    # -------------------------------------------------------------------------
    # DEDUPLICATION
    # -------------------------------------------------------------------------

    def report_exists(self, report_id: int) -> bool:
        """Return True if this report_id is already in the database."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT 1 FROM reports WHERE report_id = ?", (report_id,)).fetchone()
            return row is not None
        finally:
            conn.close()

    def report_has_pdf(self, report_id: int) -> bool:
        """Return True if report exists AND has_pdf=1."""
        conn = self._connect()
        try:
            row = conn.execute("SELECT has_pdf FROM reports WHERE report_id = ?", (report_id,)).fetchone()
            if row is None:
                return False
            return bool(row[0])
        finally:
            conn.close()

    # -------------------------------------------------------------------------
    # INSERT
    # -------------------------------------------------------------------------

    def insert_report(
        self,
        metadata: dict,
        chunks: list[dict],
        has_pdf: bool = False,
        has_content: bool = False,
        pdf_pages: int = 0,
        source_object_key: str | None = None,
    ) -> bool:
        """
        Insert a report and its text chunks.
        If the report already exists, skips silently (idempotent).

        Args:
            metadata: Parsed metadata.json dict
            chunks: List of {"source_type": "pdf"|"html", "content": str}, optionally
                with "page_start" / "page_end" (1-based PDF pages; NULL when absent)
            has_pdf: Whether a PDF file was found
            has_content: Whether an HTML content file was found
            pdf_pages: Page count of the PDF

        Returns:
            True if inserted, False if already existed
        """
        report_id = metadata.get("id")
        if self.report_exists(report_id):
            return False

        # Flatten metadata fields
        date_obj = metadata.get("date", {})
        date_str = (
            date_obj.get("original", date_obj.get("created", "")) if isinstance(date_obj, dict) else str(date_obj)
        )[:10]  # keep only YYYY-MM-DD

        sources = metadata.get("source", [])
        source_name = sources[0].get("shortname", "") if sources else ""

        countries = [c.get("name", "") for c in metadata.get("countries", [])]
        themes = [t.get("name", "") for t in metadata.get("themes", [])]

        formats = metadata.get("format", [])
        format_type = formats[0].get("name", "") if formats else ""

        languages = metadata.get("language", [])
        language = languages[0].get("code", "") if languages else ""

        from datetime import datetime as _dt

        now = _dt.now(UTC).isoformat()

        conn = self._connect()
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO reports
                        (report_id, title, date, source, url, countries, themes,
                         format_type, language, has_pdf, has_content, pdf_pages,
                         total_chunks, ingested_at, source_object_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        report_id,
                        metadata.get("title", ""),
                        date_str,
                        source_name,
                        metadata.get("url", ""),
                        json.dumps(countries, ensure_ascii=False),
                        json.dumps(themes, ensure_ascii=False),
                        format_type,
                        language,
                        int(has_pdf),
                        int(has_content),
                        pdf_pages,
                        len(chunks),
                        now,
                        source_object_key,
                    ),
                )

                for idx, chunk in enumerate(chunks):
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO chunks
                            (report_id, chunk_index, source_type, content, char_count,
                             page_start, page_end)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            report_id,
                            idx,
                            chunk["source_type"],
                            chunk["content"],
                            len(chunk["content"]),
                            chunk.get("page_start"),
                            chunk.get("page_end"),
                        ),
                    )
        finally:
            conn.close()

        return True

    # -------------------------------------------------------------------------
    # STATS
    # -------------------------------------------------------------------------

    def get_stats(self) -> dict:
        conn = self._connect()
        try:
            row = conn.execute("SELECT COUNT(*) as reports FROM reports").fetchone()
            row2 = conn.execute("SELECT COUNT(*) as chunks FROM chunks").fetchone()
            row3 = conn.execute("SELECT COUNT(*) as with_pdf FROM reports WHERE has_pdf = 1").fetchone()
            row4 = conn.execute("SELECT COUNT(*) as with_content FROM reports WHERE has_content = 1").fetchone()
            size_bytes = Path(self.db_path).stat().st_size if Path(self.db_path).exists() else 0
            return {
                "reports": row["reports"],
                "chunks": row2["chunks"],
                "with_pdf": row3["with_pdf"],
                "with_content": row4["with_content"],
                "db_size_kb": round(size_bytes / 1024, 1),
            }
        finally:
            conn.close()

    def close(self):
        """No-op — kept for backward compatibility. Connections are per-operation."""
        pass

    # -------------------------------------------------------------------------
    # SINGLE REPORT DELETE (for rollback)
    # -------------------------------------------------------------------------

    def delete_report(self, report_id: int) -> bool:
        """Delete a single report and its chunks by report_id.

        Used for rollback when ChromaDB insert fails after SQLite insert.
        Returns True if a report was deleted, False if not found.
        """
        conn = self._connect()
        try:
            # Delete chunks first (FK constraint)
            conn.execute("DELETE FROM chunks WHERE report_id = ?", (report_id,))
            conn.execute("DELETE FROM report_tables WHERE report_id = ?", (report_id,))
            conn.execute("DELETE FROM table_scans WHERE report_id = ?", (report_id,))
            cursor = conn.execute("DELETE FROM reports WHERE report_id = ?", (report_id,))
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

    # -------------------------------------------------------------------------
    # PURGE OLD DATA
    # -------------------------------------------------------------------------

    def purge_old_reports(self, days: int = 180) -> int:
        """Delete reports (and their chunks) older than `days` days.

        Returns the number of reports purged.
        """
        from datetime import timedelta

        cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        conn = self._connect()
        try:
            # Get report_ids to purge (needed for ChromaDB cleanup)
            old_ids = [
                row[0] for row in conn.execute("SELECT report_id FROM reports WHERE date < ?", (cutoff,)).fetchall()
            ]
            if not old_ids:
                return 0
            # Batch IN (...) clauses to stay well below SQLITE_MAX_VARIABLE_NUMBER.
            for i in range(0, len(old_ids), 500):
                batch = old_ids[i : i + 500]
                placeholders = ",".join("?" * len(batch))
                # Delete chunks first (FK constraint)
                conn.execute(f"DELETE FROM chunks WHERE report_id IN ({placeholders})", batch)
                conn.execute(f"DELETE FROM report_tables WHERE report_id IN ({placeholders})", batch)
                conn.execute(f"DELETE FROM table_scans WHERE report_id IN ({placeholders})", batch)
                # Delete reports
                conn.execute(f"DELETE FROM reports WHERE report_id IN ({placeholders})", batch)
            conn.commit()
            return len(old_ids)
        finally:
            conn.close()

    def get_old_report_ids(self, days: int = 180) -> list[int]:
        """Return list of report_ids older than `days` days (for ChromaDB purge)."""
        from datetime import timedelta

        cutoff = (datetime.now(UTC) - timedelta(days=days)).strftime("%Y-%m-%d")
        conn = self._connect()
        try:
            return [
                row[0] for row in conn.execute("SELECT report_id FROM reports WHERE date < ?", (cutoff,)).fetchall()
            ]
        finally:
            conn.close()


# ============================================================================
# TEXT CHUNKING
# ============================================================================


def chunk_spans(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[tuple[str, int, int]]:
    """
    Split text into overlapping chunks, returning each chunk with its offsets.

    Returns (chunk, start, end) where text[start:end] of the normalised text
    equals chunk (end exclusive). Tries to break at sentence/paragraph
    boundaries when possible.
    """
    text = text.strip()
    if not text:
        return []

    # Normalize whitespace
    text = re.sub(r"\n{3,}", "\n\n", text)

    spans = []
    start = 0
    while start < len(text):
        end = start + chunk_size

        if end < len(text):
            # Try to break at paragraph, sentence, or word boundary
            for sep in ["\n\n", "\n", ". ", " "]:
                boundary = text.rfind(sep, start, end)
                if boundary > start + overlap:
                    end = boundary + len(sep)
                    break

        segment = text[start:end]
        chunk = segment.strip()
        if chunk:
            lead = len(segment) - len(segment.lstrip())
            trail = len(segment) - len(segment.rstrip())
            spans.append((chunk, start + lead, end - trail))

        start = end - overlap

    return spans


def chunk_text(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """
    Split text into overlapping chunks for RAG embedding.
    Tries to break at sentence/paragraph boundaries when possible.
    """
    return [chunk for chunk, _, _ in chunk_spans(text, chunk_size, overlap)]


def chunk_pdf_pages(
    pages: list[tuple[int, str]], chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP
) -> list[dict]:
    """
    Chunk PDF pages and record the 1-based physical page range of each chunk.

    The chunk texts are identical to chunk_text() of the pages joined by blank
    lines, so this is a drop-in replacement for the text-only path.
    Each returned dict has "text", "page_start" and "page_end".
    Pages with no text are skipped but keep their own page numbers.
    """
    segments = []
    for number, page_text in pages:
        cleaned = NORMALISE_NEWLINES_RE.sub("\n\n", page_text.strip())
        if cleaned:
            segments.append((number, cleaned))

    text = "\n\n".join(cleaned for _, cleaned in segments)
    starts = []
    position = 0
    for _, cleaned in segments:
        starts.append(position)
        position += len(cleaned) + 2  # the "\n\n" separator

    pieces = []
    for chunk, start, end in chunk_spans(text, chunk_size, overlap):
        first = bisect_right(starts, start) - 1
        last = bisect_right(starts, end - 1) - 1
        pieces.append(
            {
                "text": chunk,
                "page_start": segments[first][0],
                "page_end": segments[last][0],
            }
        )
    return pieces


def build_chunk_with_header(raw_chunk: str, metadata: dict, source_type: str) -> str:
    """
    Prepend a compact metadata header to each chunk so the LLM has context
    when retrieving it in RAG.

    Format:
        [REPORT: <title> | SOURCE: <org> | DATE: <date> | COUNTRIES: <list> | TYPE: <source_type>]
        <chunk text>
    """
    sources = metadata.get("source", [])
    source_name = sources[0].get("shortname", "") if sources else ""

    date_obj = metadata.get("date", {})
    date_str = (date_obj.get("original", date_obj.get("created", "")) if isinstance(date_obj, dict) else str(date_obj))[
        :10
    ]

    countries = [c.get("shortname", c.get("name", "")) for c in metadata.get("countries", [])]
    country_str = ", ".join(countries[:5])  # max 5 for brevity

    header = (
        f"[REPORT: {metadata.get('title', '')} | "
        f"SOURCE: {source_name} | "
        f"DATE: {date_str} | "
        f"COUNTRIES: {country_str} | "
        f"TYPE: {source_type.upper()}]\n"
    )
    return header + raw_chunk


# ============================================================================
# PDF TEXT EXTRACTION
# ============================================================================


def read_pdf_pages(source) -> tuple[list[tuple[int, str]], int]:
    """
    Read a PDF with pypdf and return ([(page_number, text), ...], page_count).

    page_number is the 1-based physical page index. Pages without text are
    kept in the list with an empty string. Raises on any reader error.
    """
    from pypdf import PdfReader

    reader = PdfReader(source)
    pages = []
    for number, page in enumerate(reader.pages, 1):
        page_text = page.extract_text()
        if page_text:
            pages.append((number, page_text.strip()))
    return pages, len(reader.pages)


def extract_pdf_pages(source) -> tuple[list[tuple[int, str]], int]:
    """
    Extract per-page text from a PDF path or binary file object.
    Returns ([(page_number, text), ...], page_count), or ([], 0) on any failure.
    """
    try:
        return read_pdf_pages(source)
    except Exception as e:
        logger.warning(f"PDF text extraction failed for {source}: {e}")
        return [], 0


def extract_pdf_text(pdf_path: str) -> tuple[str, int]:
    """
    Extract text from a PDF file using PyPDF2.
    Returns (text, page_count).
    """
    pages, page_count = extract_pdf_pages(pdf_path)
    return "\n\n".join(text for _, text in pages), page_count


def get_db(db_path: str = DEFAULT_DB_PATH) -> DatabaseManager:
    """Get a DatabaseManager instance."""
    return DatabaseManager(db_path)
