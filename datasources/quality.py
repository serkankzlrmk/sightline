"""
datasources.quality — data-quality gates for the report corpus and indicators.

Roadmap Phase 1 ("veri kalitesi kapıları"). The goal is not a dashboard but a
**decision**: is the corpus good enough for SITREP, the agent and the MCP
surface right now, and if not, exactly which threshold failed?

Gates (all env-tunable, defaults chosen for a daily-ingested corpus):
    DQ_MAX_STALE_DAYS        corpus newest report age (default 7)
    DQ_MIN_PUBLISHERS        distinct publishers (default 20)
    DQ_MIN_CONTENT_RATIO     reports with extracted content (default 0.80)
    DQ_MIN_CHUNK_COVERAGE    reports with >=1 chunk (default 0.80)
    DQ_MAX_DUP_TITLES        duplicate title ratio (default 0.05)
    DQ_MAX_INDICATOR_STALE_DAYS  indicator source freshness (default 45)

A04 adds the ingest run-ledger section (``datasources/source_runs.py``) and a
**separate** ``source_fetch_health`` gate. The existing ``indicator_freshness``
/ ``indicator_row_staleness`` gates answer "how old is the stored observation?";
the fetch gate answers "did the last download/run succeed?". A source can be
observation-fresh and still be broken (the download failed and the old rows
were never replaced) or observation-stale while downloading fine (the provider
publishes rarely); the two axes are never merged.

Everything is read-only and deterministic: no network, no LLM.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import UTC, date, datetime, timedelta

from datasources.source_runs import FAILING_STATUS_LABELS

logger = logging.getLogger(__name__)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


# Run-ledger status labels that mean the *download/run* did not finish cleanly
# live in the ledger module (``FAILING_STATUS_LABELS``) so the gate, the admin
# payloads and the weekly report cannot drift. ``running`` is pass-but-noted,
# ``healthy`` passes. These labels are about fetch health, never about the age
# of the observation (the indicator_* gates below).
SOURCE_FETCH_NOTE_LABELS = ("running",)


def corpus_db_path() -> str:
    return os.getenv("MCP_CORPUS_DB_PATH") or os.getenv("DB_PATH", "reliefweb.db")


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('table','view') AND name = ?", (name,)).fetchone()
    return row is not None


def corpus_snapshot(conn: sqlite3.Connection) -> dict:
    """Structural + freshness facts about the report corpus."""
    snap: dict = {
        "available": False,
        "reports": 0,
        "publishers": 0,
        "latest_date": "",
        "freshness_days": None,
        "content_ratio": 0.0,
        "chunk_coverage": 0.0,
        "duplicate_title_ratio": 0.0,
        "missing_url": 0,
        "missing_date": 0,
        "chunks": 0,
        "orphan_chunks": 0,
        "empty_chunks": 0,
        "fts_indexed": 0,
        "fts_available": False,
    }
    if not _table_exists(conn, "reports"):
        return snap
    snap["available"] = True

    reports = conn.execute("SELECT COUNT(*) AS c FROM reports").fetchone()["c"]
    snap["reports"] = int(reports)
    if reports == 0:
        return snap

    snap["publishers"] = int(conn.execute("SELECT COUNT(DISTINCT source) AS c FROM reports").fetchone()["c"])
    latest = conn.execute("SELECT MAX(date) AS d FROM reports").fetchone()["d"] or ""
    snap["latest_date"] = latest[:10]
    if snap["latest_date"]:
        try:
            age = (date.today() - date.fromisoformat(snap["latest_date"])).days
            snap["freshness_days"] = int(age)
        except ValueError:
            snap["freshness_days"] = None

    with_content = conn.execute("SELECT COUNT(*) AS c FROM reports WHERE has_content = 1").fetchone()["c"]
    snap["content_ratio"] = round(with_content / reports, 3)

    # Infographics and maps are image-only PDFs: they structurally cannot yield
    # extractable text, so counting them against extraction quality punishes the
    # corpus for content it genuinely cannot parse. Track both views honestly.
    image_only = conn.execute(
        "SELECT COUNT(*) AS c FROM reports "
        "WHERE has_content = 0 AND has_pdf = 1 "
        "AND format_type IN ('Infographic', 'Map')"
    ).fetchone()["c"]
    text_bearing = max(0, reports - image_only)
    tb_with_content = max(0, with_content - 0)
    snap["image_only_reports"] = int(image_only)
    snap["text_bearing_reports"] = int(text_bearing)
    snap["text_bearing_ratio"] = round(tb_with_content / text_bearing, 3) if text_bearing else 0.0

    snap["missing_url"] = int(
        conn.execute("SELECT COUNT(*) AS c FROM reports WHERE url IS NULL OR url = ''").fetchone()["c"]
    )
    snap["missing_date"] = int(
        conn.execute("SELECT COUNT(*) AS c FROM reports WHERE date IS NULL OR date = ''").fetchone()["c"]
    )

    # Ratio of *extra* rows sharing an already-seen title (duplicate ingestion),
    # not the number of title groups — 10 copies of one title is 9 surplus rows.
    dup_rows = conn.execute(
        "SELECT COALESCE(SUM(n), 0) AS total, COUNT(*) AS groups FROM ("
        "  SELECT LOWER(title) t, COUNT(*) n FROM reports GROUP BY LOWER(title) HAVING n > 1"
        ")"
    ).fetchone()
    surplus = max(0, int(dup_rows["total"]) - int(dup_rows["groups"]))
    snap["duplicate_title_ratio"] = round(surplus / reports, 4)

    if _table_exists(conn, "chunks"):
        chunks = conn.execute("SELECT COUNT(*) AS c FROM chunks").fetchone()["c"]
        snap["chunks"] = int(chunks)
        with_chunks = conn.execute("SELECT COUNT(DISTINCT report_id) AS c FROM chunks").fetchone()["c"]
        snap["chunk_coverage"] = round(with_chunks / reports, 3)
        snap["orphan_chunks"] = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM chunks c LEFT JOIN reports r "
                "ON r.report_id = c.report_id WHERE r.report_id IS NULL"
            ).fetchone()["c"]
        )
        snap["empty_chunks"] = int(
            conn.execute("SELECT COUNT(*) AS c FROM chunks WHERE content IS NULL OR TRIM(content) = ''").fetchone()["c"]
        )
        if _table_exists(conn, "chunks_fts"):
            snap["fts_available"] = True
            snap["fts_indexed"] = int(conn.execute("SELECT COUNT(*) AS c FROM chunks_fts").fetchone()["c"])
    return snap


def indicator_snapshot() -> dict:
    try:
        from datasources import indicator_quality_report, indicator_summary

        summary = indicator_summary() or {}
        quality = indicator_quality_report() or {}
        return {
            "points": summary.get("points", 0),
            "countries": summary.get("countries", 0),
            "by_tier": summary.get("by_tier", {}),
            "stale_sources": quality.get("stale_sources", []),
            "tier_conflicts": quality.get("tier_conflict_count", 0),
            "missing_pcode": quality.get("missing_pcode_count", 0),
        }
    except Exception as exc:  # noqa: BLE001 — a broken store must not break the report
        logger.warning("indicator snapshot failed: %s", exc)
        return {"points": 0, "error": str(exc)}


def source_run_snapshot() -> dict:
    """Run-ledger section for the quality report (A04, read-only).

    Never raises: a missing/unreadable ledger degrades to an ``available:
    False`` section whose instrumented sources are explicitly ``missing`` so the
    report still shows *which* downloads could not be verified.
    """
    try:
        from datasources.source_runs import summary

        section = summary()
        section["available"] = True
        return section
    except Exception as exc:  # noqa: BLE001 — the ledger is additive; never break the report
        logger.warning("source run snapshot failed: %s", exc)
        sources: dict[str, dict] = {}
        try:
            from datasources.source_runs import instrumented_sources

            for name in instrumented_sources():
                sources[name] = {
                    "status_label": "missing",
                    "fetch_status": "missing",
                    "last_attempt_at": "",
                    "last_attempt_age_hours": None,
                    "last_success_at": "",
                    "last_success_age_hours": None,
                    "last_error_class": "",
                    "observation": {"latest": "", "age_days": None, "count": 0},
                    "recent_runs": [],
                }
        except Exception:  # noqa: BLE001 — no ledger module at all
            pass
        return {
            "available": False,
            "error": f"{type(exc).__name__}: {exc}",
            "instrumented_sources": list(sources),
            "max_age_hours": None,
            "sources": sources,
            "run_history": [],
        }


def source_fetch_status(source_runs: dict | None = None) -> dict:
    """Classify the ledger section for the fetch-health gate.

    Returns ``{"ok", "empty_ledger", "failing", "running", "healthy", "details"}``.
    ``details`` always carries one ``name: label (last success …, error class …)``
    line per instrumented source so the gate detail lists every source.

    A completely empty ledger (no run history at all) cannot distinguish "the
    schedule has not run yet" from "the source is missing", so it passes
    with an explicit note; once *any* run row exists, a ``missing``/failed/
    partial/interrupted/fetch_stale label fails the gate.
    """
    section = source_runs if isinstance(source_runs, dict) else {}
    raw_sources = section.get("sources")
    sources = raw_sources if isinstance(raw_sources, dict) else {}
    history = section.get("run_history")
    history_rows = history if isinstance(history, list) else []

    failing: list[str] = []
    running: list[str] = []
    healthy: list[str] = []
    details: list[str] = []
    labels: list[str] = []
    for name in sorted(sources):
        state = sources.get(name) if isinstance(sources.get(name), dict) else {}
        label = str(state.get("status_label") or "missing")
        labels.append(label)
        last_success = state.get("last_success_at") or "never"
        age = state.get("last_success_age_hours")
        age_txt = f"{age}h ago" if isinstance(age, (int, float)) else "n/a"
        error_class = state.get("last_error_class") or "none"
        details.append(f"{name}: {label} (last success {last_success} / {age_txt}, error class {error_class})")
        if label == "healthy":
            healthy.append(name)
        elif label in SOURCE_FETCH_NOTE_LABELS:
            running.append(name)
        elif label in FAILING_STATUS_LABELS:
            failing.append(name)
        else:
            # Unknown label: fail closed so a new ledger state cannot silently
            # pass the gate (e.g. a status written by a future version).
            failing.append(name)

    empty_ledger = bool(sources) and not history_rows and set(labels) <= {"missing"}
    if not sources:
        return {
            "ok": True,
            "empty_ledger": False,
            "failing": [],
            "running": [],
            "healthy": [],
            "details": ["run ledger unavailable — no instrumented source state"],
        }
    if empty_ledger:
        return {
            "ok": True,
            "empty_ledger": True,
            "failing": [],
            "running": [],
            "healthy": [],
            "details": [f"{name}: missing (no run recorded)" for name in sorted(sources)],
        }
    return {
        "ok": not failing,
        "empty_ledger": False,
        "failing": failing,
        "running": running,
        "healthy": healthy,
        "details": details,
    }


def source_fetch_check(source_runs: dict | None = None) -> dict:
    """The ``source_fetch_health`` gate: download/run health, not data age."""
    status = source_fetch_status(source_runs)
    if status["empty_ledger"]:
        detail = "run ledger empty — no instrumented source has run yet (" + "; ".join(status["details"]) + ")"
    elif status["ok"]:
        detail = (
            "all instrumented sources healthy: " + "; ".join(status["details"])
            if status["details"]
            else "no instrumented sources declared"
        )
    else:
        detail = "unhealthy source download(s): " + "; ".join(status["details"])
    return {"name": "source_fetch_health", "ok": bool(status["ok"]), "detail": detail}


def evaluate(snapshot: dict, indicators: dict, source_runs: dict | None = None) -> list[dict]:
    """Turn facts into pass/fail gates with an explicit threshold in the detail.

    ``source_runs`` is the run-ledger section (``None`` when the caller has no
    ledger). It feeds the additive ``source_fetch_health`` gate, which is
    deliberately separate from the observation-freshness gates below.
    """
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    if not snapshot.get("available"):
        add("corpus_available", False, "corpus database has no reports table")
        _add_indicator_checks(add, indicators)
        checks.append(source_fetch_check(source_runs))
        return checks
    reports = snapshot.get("reports", 0)
    add("corpus_present", reports > 0, f"{reports} reports")

    max_stale = _env_int("DQ_MAX_STALE_DAYS", 7)
    fresh_days = snapshot.get("freshness_days")
    add(
        "corpus_fresh",
        fresh_days is not None and fresh_days <= max_stale,
        f"newest report {snapshot.get('latest_date') or 'n/a'} "
        f"({fresh_days if fresh_days is not None else '?'} days old, max {max_stale})",
    )

    min_publishers = _env_int("DQ_MIN_PUBLISHERS", 20)
    add(
        "publisher_diversity",
        snapshot.get("publishers", 0) >= min_publishers,
        f"{snapshot.get('publishers', 0)} publishers (min {min_publishers})",
    )

    min_content = _env_float("DQ_MIN_CONTENT_RATIO", 0.80)
    ratio = snapshot.get("text_bearing_ratio", snapshot.get("content_ratio", 0))
    add(
        "content_extraction",
        ratio >= min_content,
        f"extraction {ratio:.0%} of text-bearing reports (min {min_content:.0%}); "
        f"{snapshot.get('image_only_reports', 0)} image-only PDFs excluded, "
        f"overall {snapshot.get('content_ratio', 0):.0%}",
    )

    min_chunks = _env_float("DQ_MIN_CHUNK_COVERAGE", 0.80)
    add(
        "chunk_coverage",
        snapshot.get("chunk_coverage", 0) >= min_chunks,
        f"chunk coverage {snapshot.get('chunk_coverage', 0):.0%} (min {min_chunks:.0%})",
    )

    max_dupes = _env_float("DQ_MAX_DUP_TITLES", 0.05)
    add(
        "duplicate_titles",
        snapshot.get("duplicate_title_ratio", 0) <= max_dupes,
        f"duplicate title ratio {snapshot.get('duplicate_title_ratio', 0):.1%} (max {max_dupes:.0%})",
    )

    add(
        "no_orphan_chunks",
        snapshot.get("orphan_chunks", 0) == 0,
        f"{snapshot.get('orphan_chunks', 0)} chunks without a report row",
    )

    chunks = snapshot.get("chunks", 0)
    indexed = snapshot.get("fts_indexed", 0)
    try:
        from sightline_read import views as _views

        conn = _connect(snapshot.get("_db_path") or corpus_db_path())
        try:
            missing = _views.missing_objects(conn)
        finally:
            conn.close()
        add(
            "curated_views_present",
            not missing["missing_views"] and not missing["missing_indexes"],
            "views/indexes ready"
            if not missing["missing_views"] and not missing["missing_indexes"]
            else f"run scripts/prepare_corpus.py (missing: {missing['missing_views'] + missing['missing_indexes']})",
        )
    except Exception as exc:  # noqa: BLE001
        add("curated_views_present", False, f"could not check views: {exc}")

    add(
        "search_index_complete",
        snapshot.get("fts_available") and indexed >= chunks,
        f"{indexed}/{chunks} chunks indexed"
        + ("" if snapshot.get("fts_available") else " (index missing — run scripts/build_fts_index.py)"),
    )

    _add_indicator_checks(add, indicators)
    # A04: download/run health, fed by the ingest run ledger. Appended last; it
    # never replaces or merges into the observation-freshness gates above.
    checks.append(source_fetch_check(source_runs))
    return checks


def _add_indicator_checks(add, indicators: dict) -> None:
    """Observation-freshness gates: how old is the stored *data*, not the download."""
    stale = indicators.get("stale_sources", []) if isinstance(indicators, dict) else []
    add(
        "indicator_freshness",
        not stale,
        "all indicator sources within their per-source freshness window"
        if not stale
        else f"{len(stale)} source(s) past their freshness window: "
        + ", ".join(f"{s.get('source')}@{s.get('latest')} (max {s.get('max_days', '?')}d)" for s in stale[:5]),
    )
    max_row_days = _env_int("DQ_MAX_INDICATOR_ROW_STALE_DAYS", 365)
    stale_rows = stale_indicator_rows(max_row_days)
    add(
        "indicator_row_staleness",
        not stale_rows,
        f"no indicator older than {max_row_days} days"
        if not stale_rows
        else f"{len(stale_rows)} indicator(s) older than {max_row_days} days: "
        + ", ".join(f"{r.get('indicator')}@{r.get('latest_as_of')}" for r in stale_rows[:5]),
    )

    conflicts = indicators.get("tier_conflicts", 0) if isinstance(indicators, dict) else 0
    add(
        "indicator_tier_conflicts",
        conflicts == 0,
        f"{conflicts} cross-tier conflict(s) needing adjudication",
    )


def stale_indicator_rows(max_days: int = 365) -> list[dict]:
    """Indicators whose newest reading is older than max_days (ages in days)."""
    import sqlite3

    from datasources import indicators as _ind

    try:
        conn = sqlite3.connect(_ind.db_path(), timeout=5)
        conn.row_factory = sqlite3.Row
        try:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT source, indicator, latest_as_of, age_days FROM v_indicator_freshness "
                    "WHERE age_days > ? ORDER BY age_days DESC",
                    (max_days,),
                ).fetchall()
            ]
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — missing indicator DB is handled elsewhere
        return []


def report(*, db_path: str | None = None) -> dict:
    """Full quality report: facts, gates and an overall verdict."""
    path = db_path or corpus_db_path()
    snapshot: dict = {}
    try:
        conn = _connect(path)
        try:
            snapshot = corpus_snapshot(conn)
        finally:
            conn.close()
    except sqlite3.OperationalError as exc:
        snapshot = {"available": False, "error": str(exc)}
    snapshot["_db_path"] = path
    indicators = indicator_snapshot()
    source_runs = source_run_snapshot()
    checks = evaluate(snapshot, indicators, source_runs)
    failed = [c for c in checks if not c["ok"]]
    source_runs["failing_sources"] = source_fetch_status(source_runs)["failing"]
    return {
        "ok": not failed,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "database": path,
        "corpus": snapshot,
        "indicators": indicators,
        # A04 additive section: instrumented source run outcomes (fetch health,
        # last success, error class, observation age, compact run history).
        "source_runs": source_runs,
        "checks": checks,
        "failed": [c["name"] for c in failed],
        "summary": f"{len(checks) - len(failed)}/{len(checks)} quality gates passed",
    }


def write_report(payload: dict, output_dir: str | None = None) -> str:
    """Persist the latest report for the admin view / operators."""
    base = output_dir or os.getenv("OUTPUT_DIR", "output")
    directory = os.path.join(base, "data_quality")
    os.makedirs(directory, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d")
    path = os.path.join(directory, f"{stamp}.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    latest = os.path.join(directory, "latest.json")
    with open(latest, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return path


def stale_window(days: int) -> str:
    """Helper for tests/ops: the cutoff date for a freshness window."""
    return (date.today() - timedelta(days=days)).isoformat()
