"""
mcp_server.quality_log — aggregate SITREP draft scores (no draft text stored).

The assistant writes the report; this module only records *scores* so quality can
be watched over time: citation discipline, structural coverage, pass rate. Draft
text never leaves the client for storage — privacy by construction.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time

_LOCK = threading.Lock()
_SCHEMA_READY = False
_DB_OVERRIDE: str | None = None


def configure(path: str) -> None:
    global _DB_OVERRIDE, _SCHEMA_READY
    _DB_OVERRIDE = str(path) if path else None
    _SCHEMA_READY = False


def db_path() -> str:
    return _DB_OVERRIDE or os.getenv("MCP_EVENTS_DB_PATH", "mcp_events.db")


def reset_schema_cache() -> None:
    global _SCHEMA_READY
    _SCHEMA_READY = False


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(db_path(), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    _ensure_schema(conn)
    return conn


def _ensure_schema(conn: sqlite3.Connection) -> None:
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    with _LOCK:
        if _SCHEMA_READY:
            return
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sitrep_quality_scores (
                id                 INTEGER PRIMARY KEY AUTOINCREMENT,
                ts                 REAL    NOT NULL,
                day                TEXT    NOT NULL,
                uid                TEXT    NOT NULL DEFAULT '',
                client             TEXT    NOT NULL DEFAULT '',
                score              REAL    NOT NULL,
                harness_score      REAL    NOT NULL DEFAULT 0,
                citation_score     REAL    NOT NULL DEFAULT 0,
                numeric_sentences  INTEGER NOT NULL DEFAULT 0,
                uncited_sentences  INTEGER NOT NULL DEFAULT 0,
                passed             INTEGER NOT NULL DEFAULT 0
            );
            CREATE INDEX IF NOT EXISTS idx_quality_day ON sitrep_quality_scores(day);
            """
        )
        _SCHEMA_READY = True


def record(
    *,
    uid: str,
    client: str = "",
    score: float,
    harness_score: float = 0.0,
    citation_score: float = 0.0,
    numeric_sentences: int = 0,
    uncited_sentences: int = 0,
    passed: bool = False,
) -> None:
    ts = time.time()
    day = time.strftime("%Y-%m-%d", time.gmtime(ts))
    conn = _connect()
    try:
        with conn:
            conn.execute(
                "INSERT INTO sitrep_quality_scores "
                "(ts, day, uid, client, score, harness_score, citation_score, "
                " numeric_sentences, uncited_sentences, passed) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    ts,
                    day,
                    uid,
                    client,
                    float(score),
                    float(harness_score),
                    float(citation_score),
                    int(numeric_sentences),
                    int(uncited_sentences),
                    1 if passed else 0,
                ),
            )
    finally:
        conn.close()


def summary(days: int = 30) -> dict:
    """Score distribution for the last N days (admin view)."""
    since = time.time() - max(1, int(days)) * 86400
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS n, AVG(score) AS avg, AVG(citation_score) AS cit, "
            "AVG(harness_score) AS har, SUM(passed) AS passed, "
            "SUM(numeric_sentences) AS nums, SUM(uncited_sentences) AS uncited "
            "FROM sitrep_quality_scores WHERE ts >= ?",
            (since,),
        ).fetchone()
        scores = [
            r["score"]
            for r in conn.execute(
                "SELECT score FROM sitrep_quality_scores WHERE ts >= ? ORDER BY score", (since,)
            ).fetchall()
        ]
        recent = [
            {
                "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["ts"])),
                "score": round(r["score"], 1),
                "passed": bool(r["passed"]),
                "numeric_sentences": r["numeric_sentences"],
                "uncited_sentences": r["uncited_sentences"],
            }
            for r in conn.execute(
                "SELECT ts, score, passed, numeric_sentences, uncited_sentences "
                "FROM sitrep_quality_scores ORDER BY ts DESC LIMIT 20"
            ).fetchall()
        ]
        n = int(row["n"] or 0)
        median = scores[n // 2] if scores else 0.0
        return {
            "window_days": int(days),
            "submissions": n,
            "average_score": round(float(row["avg"] or 0.0), 1),
            "median_score": round(float(median), 1),
            "average_citation_score": round(float(row["cit"] or 0.0), 1),
            "average_structure_score": round(float(row["har"] or 0.0), 1),
            "pass_rate": round((float(row["passed"] or 0) / n) if n else 0.0, 3),
            "numeric_sentences": int(row["nums"] or 0),
            "uncited_sentences": int(row["uncited"] or 0),
            "recent": recent,
        }
    finally:
        conn.close()
