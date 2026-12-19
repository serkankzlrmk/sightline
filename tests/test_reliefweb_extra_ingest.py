"""Extra ReliefWeb corpus ingests at 12:05 and 18:05 UTC (scripts/daily_scheduler.sh).

The extra slots run only ``daily_ingest.py --no-purge`` under the shared ingest
lock. Re-fetching a report that is already stored must not rewrite its row, so
``ingested_at`` keeps the first-ingest time.
"""

from __future__ import annotations

import re
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

SCHEDULER = Path(__file__).resolve().parents[1] / "scripts" / "daily_scheduler.sh"


def _text() -> str:
    return SCHEDULER.read_text(encoding="utf-8")


def _function(name: str) -> str:
    text = _text()
    start = text.index(f"{name}() {{")
    end = text.index("\n}\n", start)
    return text[start : end + 3]


def _loop_body() -> str:
    return _function("reliefweb_extra_ingest_loop")


def test_default_slots_are_1205_and_1805_utc():
    assert 'RELIEFWEB_EXTRA_INGEST_TIMES=${RELIEFWEB_EXTRA_INGEST_TIMES-"12:05 18:05"}' in _text()


def test_extra_loop_runs_only_the_corpus_ingest_under_the_shared_lock():
    body = _loop_body()
    assert "python scripts/daily_ingest.py --no-purge || extra_rc=$?" in body
    assert "mkdir /tmp/sightline-daily-ingest.lock" in body
    assert "rmdir /tmp/sightline-daily-ingest.lock" in body
    for forbidden in ("--purge-only", "--source", "--backfill", "daily_visual_pipeline", "LAST_RUN_FILE"):
        assert forbidden not in body, f"extra ingest must not run {forbidden}"


def test_extra_loop_is_started_in_the_background():
    assert re.search(r"^\s*reliefweb_extra_ingest_loop &$", _text(), re.M)


def test_daily_loop_waits_when_the_lock_is_busy():
    text = _text()
    assert "[daily] ingest lock busy; retrying in 60s" in text


def _next_run(slots: str) -> str:
    script = f'RELIEFWEB_EXTRA_INGEST_TIMES="{slots}"\n{_function("next_extra_ingest_run")}next_extra_ingest_run\n'
    out = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=True)
    return out.stdout.strip()


def test_next_run_is_the_nearest_future_slot():
    out = _next_run("12:05 18:05")
    ts = int(out)
    now = time.time()
    assert now < ts <= now + 86400
    assert datetime.fromtimestamp(ts, UTC).strftime("%H:%M") in ("12:05", "18:05")
    # Every slot scheduled from the same instant is at or after the chosen one.
    assert ts <= int(_next_run("12:05")) and ts <= int(_next_run("18:05"))


def test_next_run_is_empty_without_valid_slots():
    assert _next_run("") == ""
    assert _next_run("not-a-time") == ""


def test_refetching_a_stored_report_keeps_ingested_at(tmp_path):
    from reliefweb_api.db_manager import DatabaseManager

    db = DatabaseManager(str(tmp_path / "corpus.db"))
    meta = {"id": 4242, "title": "Flash update", "date": {"original": "2026-12-19T10:00:00+00:00"}}
    chunks = [{"source_type": "html", "content": "First version."}]
    assert db.insert_report(meta, chunks, has_content=True) is True
    conn = db._connect()
    first = conn.execute("SELECT ingested_at, title FROM reports WHERE report_id = 4242").fetchone()
    conn.close()

    time.sleep(0.01)
    updated = {**meta, "title": "Flash update (revised)"}
    assert db.insert_report(updated, [{"source_type": "pdf", "content": "Second."}], has_pdf=True) is False
    conn = db._connect()
    again = conn.execute("SELECT ingested_at, title FROM reports WHERE report_id = 4242").fetchone()
    conn.close()
    db.close()
    assert tuple(again) == tuple(first)
