"""scripts/daily_ingest.py: posting-time window, high-water mark, catch-up, retries, backfill.

The ReliefWeb API is replaced by an in-memory fake (listing + per-report
ingest); the corpus DB is a temporary SQLite file. No network, no real DB.
"""

import sqlite3
import sys
from datetime import UTC, datetime, timedelta

import pytest


def _ts(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


class FakeReliefWeb:
    """Listing endpoint (POST filter on date.created / date.original) + ingest."""

    def __init__(self):
        self.reports = {}  # id -> {"created": dt, "original": dt}
        self.list_calls = []
        self.listing_down = False
        self.failing = {}  # id -> remaining failures (-1 = forever)
        self.ingest_calls = []

    def add(self, rid: int, created: str, original: str | None = None):
        self.reports[rid] = {"created": _ts(created), "original": _ts(original or created)}

    # replaces reliefweb_api.reliefweb_utils.retry_request
    def retry_request(self, method, url, json=None, **kwargs):
        if self.listing_down:
            raise ConnectionError("ReliefWeb unreachable")
        cond = json["filter"]["conditions"][0]
        field = "created" if cond["field"] == "date.created" else "original"
        lo = datetime.fromisoformat(cond["value"]["from"])
        hi = datetime.fromisoformat(cond["value"]["to"])
        self.list_calls.append((field, lo, hi, json.get("offset", 0)))
        rows = sorted(
            (r for r in self.reports.items() if lo <= r[1][field] <= hi),
            key=lambda item: (item[1]["created"], item[0]),
        )
        page = rows[json["offset"] : json["offset"] + json["limit"]]
        data = [
            {
                "id": str(rid),
                "fields": {
                    "id": rid,
                    "date": {"created": r["created"].isoformat(), "original": r["original"].isoformat()},
                },
            }
            for rid, r in page
        ]
        return _Resp({"totalCount": len(rows), "data": data})

    # replaces reliefweb_api.ingest_pipeline.ingest_from_api
    def make_ingest(self, db_path):
        def ingest_from_api(rid, db, chroma):
            self.ingest_calls.append(rid)
            left = self.failing.get(rid, 0)
            if left:
                self.failing[rid] = left - 1 if left > 0 else left
                return {"success": False, "error": "API fetch failed: 503"}
            conn = sqlite3.connect(db_path)
            conn.execute(
                "INSERT OR REPLACE INTO reports (report_id, title, date, has_pdf, ingested_at) VALUES (?, ?, ?, 1, ?)",
                (rid, f"r{rid}", self.reports[rid]["original"].date().isoformat(), "now"),
            )
            conn.commit()
            conn.close()
            return {"success": True, "chunks_added": 1}

        return ingest_from_api


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import reliefweb_api.ingest_pipeline as pipeline
    import reliefweb_api.ingest_status as ingest_status
    import reliefweb_api.reliefweb_utils as utils
    import scripts.daily_ingest as di
    from reliefweb_api.db_manager import DatabaseManager

    db_path = str(tmp_path / "corpus.db")
    DatabaseManager(db_path)  # create the reports table
    fake = FakeReliefWeb()
    statuses = []
    clock = {"now": _ts("2026-12-16T06:00:00")}

    monkeypatch.setattr(di, "DB_PATH", db_path)
    monkeypatch.setattr(di, "_now", lambda: clock["now"])
    monkeypatch.setattr(utils, "retry_request", fake.retry_request)
    monkeypatch.setattr(pipeline, "ingest_from_api", fake.make_ingest(db_path))
    monkeypatch.setattr(ingest_status, "write_ingest_status", lambda payload, path=None: statuses.append(payload))

    def run(*argv):
        monkeypatch.setattr(sys, "argv", ["daily_ingest.py", "--no-purge", *argv])
        return di.main()

    def in_db():
        conn = sqlite3.connect(db_path)
        try:
            return {row[0] for row in conn.execute("SELECT report_id FROM reports")}
        finally:
            conn.close()

    def state():
        from reliefweb_api.ingest_state import IngestState

        return IngestState(db_path)

    def age_failures(hours):
        state()  # make sure the table exists
        conn = sqlite3.connect(db_path)
        stamp = (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="seconds")
        conn.execute("UPDATE ingest_failures SET last_failed_at = ?", (stamp,))
        conn.commit()
        conn.close()

    class Env:
        pass

    e = Env()
    e.di, e.fake, e.statuses, e.clock, e.run, e.in_db, e.state, e.age_failures = (
        di,
        fake,
        statuses,
        clock,
        run,
        in_db,
        state,
        age_failures,
    )
    return e


# ── pure window logic ────────────────────────────────────────────────────────


def test_compute_window_first_run_uses_lookback():
    from scripts.daily_ingest import compute_window

    now = _ts("2026-12-16T06:00:00")
    since, until = compute_window(now, None, overlap_hours=2, first_run_lookback_hours=72, max_lookback_days=180)
    assert until == now
    assert since == now - timedelta(hours=72)


def test_compute_window_starts_at_high_water_minus_overlap():
    from scripts.daily_ingest import compute_window

    now = _ts("2026-12-16T06:00:00")
    hwm = _ts("2026-12-15T06:00:00")
    assert compute_window(now, hwm, overlap_hours=2)[0] == _ts("2026-12-15T04:00:00")


def test_compute_window_is_capped_at_retention_and_survives_future_mark():
    from scripts.daily_ingest import compute_window

    now = _ts("2026-12-16T06:00:00")
    since, _ = compute_window(now, _ts("2025-01-01T00:00:00"), max_lookback_days=180)
    assert since == now - timedelta(days=180)
    since, until = compute_window(now, now + timedelta(days=2), overlap_hours=2)
    assert since == now - timedelta(hours=2) and until == now


def test_split_window_covers_range_in_day_slices():
    from scripts.daily_ingest import split_window

    since, until = _ts("2026-12-01T06:00:00"), _ts("2026-12-03T18:00:00")
    slices = split_window(since, until, slice_hours=24)
    assert [s for s, _ in slices] == [since, _ts("2026-12-02T06:00:00"), _ts("2026-12-03T06:00:00")]
    assert slices[-1][1] == until
    assert split_window(until, until) == []


# ── scheduled runs ───────────────────────────────────────────────────────────


def test_first_run_ingests_late_post_and_sets_high_water_mark(env):
    # Original 10 Dec, posted 15 Dec: the old date.original query never saw it.
    env.fake.add(4242735, created="2026-12-15T09:00:00", original="2026-12-10T00:00:00")
    env.fake.add(4242800, created="2026-12-15T23:00:00")

    assert env.run() == 0
    assert env.in_db() == {4242735, 4242800}
    assert env.state().get_time("high_water_mark") == env.clock["now"]
    assert all(call[0] == "created" for call in env.fake.list_calls)
    status = env.statuses[-1]
    assert status["status"] == "completed" and status["listed"] == 2 and status["coverage"] == 1.0
    assert status["window_to"] == "2026-12-16T06:00:00+00:00"


def test_next_run_starts_from_high_water_mark_with_overlap(env):
    env.fake.add(1, created="2026-12-15T09:00:00")
    assert env.run() == 0

    env.clock["now"] = _ts("2026-12-17T06:00:00")
    env.fake.add(2, created="2026-12-16T05:30:00")  # inside the 2h overlap, indexed late
    env.fake.add(3, created="2026-12-16T20:00:00")
    env.fake.list_calls.clear()
    assert env.run() == 0

    assert env.in_db() == {1, 2, 3}
    first_from = min(call[1] for call in env.fake.list_calls)
    assert first_from == _ts("2026-12-16T04:00:00")
    assert env.state().get_time("high_water_mark") == _ts("2026-12-17T06:00:00")


def test_catch_up_after_missed_runs(env):
    env.state().set_time("high_water_mark", _ts("2026-12-01T06:00:00"))
    # The 2–4 Dec runs never happened; 1 Dec had 114 reports in the incident.
    for i in range(114):
        env.fake.add(1000 + i, created="2026-12-01T12:00:00")
    env.fake.add(2000, created="2026-12-03T12:00:00")
    env.clock["now"] = _ts("2026-12-05T06:00:00")

    assert env.run() == 0

    assert len(env.in_db()) == 115
    # Listed in day slices, and paged past the 100-per-page limit.
    assert len({(c[1], c[2]) for c in env.fake.list_calls}) == 5
    assert any(c[3] == 100 for c in env.fake.list_calls)
    assert env.state().get_time("high_water_mark") == _ts("2026-12-05T06:00:00")


def test_failed_listing_keeps_mark_and_next_run_catches_up(env):
    env.fake.add(1, created="2026-12-15T09:00:00")
    env.fake.listing_down = True
    assert env.run() == 1
    assert env.state().get_time("high_water_mark") is None
    assert env.statuses[-1]["status"] == "failed"

    env.fake.listing_down = False
    env.clock["now"] = _ts("2026-12-17T06:00:00")
    env.fake.add(2, created="2026-12-16T12:00:00")
    assert env.run() == 0
    assert env.in_db() == {1, 2}


def test_already_present_reports_are_not_fetched_again(env):
    env.fake.add(1, created="2026-12-16T05:00:00")
    assert env.run() == 0
    env.fake.ingest_calls.clear()
    env.clock["now"] = _ts("2026-12-16T07:00:00")  # overlap re-lists report 1
    assert env.run() == 0
    assert env.fake.ingest_calls == []
    assert env.statuses[-1]["skipped"] == 1


def test_dry_run_writes_nothing(env):
    env.fake.add(1, created="2026-12-15T09:00:00")
    assert env.run("--dry-run") == 0
    assert env.in_db() == set()
    assert env.state().get_time("high_water_mark") is None
    assert env.statuses == []


def test_manual_since_does_not_move_high_water_mark(env):
    env.fake.add(1, created="2026-12-02T09:00:00")
    assert env.run("--since", "2026-12-01") == 0
    assert env.in_db() == {1}
    assert env.state().get_time("high_water_mark") is None


def test_legacy_date_mode_lists_by_original_date(env):
    env.fake.add(1, created="2026-12-15T09:00:00", original="2026-12-10T00:00:00")
    assert env.run("--date", "2026-12-10") == 0
    assert env.in_db() == {1}
    assert env.fake.list_calls[0][0] == "original"
    assert env.state().get_time("high_water_mark") is None


def test_reports_past_retention_are_ignored(env):
    env.fake.add(1, created="2026-12-15T09:00:00", original="2026-01-01T00:00:00")
    assert env.run() == 0
    assert env.in_db() == set()


# ── retries ──────────────────────────────────────────────────────────────────


def test_failed_report_is_recorded_and_retried_next_run(env):
    env.fake.add(1, created="2026-12-15T09:00:00")
    env.fake.add(2, created="2026-12-15T10:00:00")
    env.fake.failing[2] = 1

    assert env.run() == 0  # one flaky report is not a failed run
    assert env.in_db() == {1}
    assert env.state().failure(2)["attempts"] == 1
    assert env.state().get_time("high_water_mark") == env.clock["now"]
    assert env.statuses[-1]["status"] == "completed_with_errors"
    assert env.statuses[-1]["pending_retries"] == 1

    # Next day: report 2 is outside the new window but comes back as a retry.
    env.age_failures(hours=24)
    env.clock["now"] = _ts("2026-12-17T06:00:00")
    assert env.run() == 0
    assert env.in_db() == {1, 2}
    assert env.state().failure(2) is None
    assert env.statuses[-1]["retries_recovered"] == 1


def test_recent_failure_is_not_retried_by_a_quick_rerun(env):
    env.fake.add(1, created="2026-12-16T05:00:00")
    env.fake.failing[1] = -1
    assert env.run() == 0
    env.fake.ingest_calls.clear()

    env.clock["now"] = _ts("2026-12-16T06:05:00")  # scheduler retry minutes later
    assert env.run() == 0
    assert env.fake.ingest_calls == []
    assert env.state().failure(1)["attempts"] == 1
    assert env.statuses[-1]["deferred"] == 1


def test_retry_stops_at_attempt_limit_and_can_be_rearmed(env):
    env.fake.add(1, created="2026-12-15T09:00:00")
    env.fake.failing[1] = -1
    limit = env.di.MAX_ATTEMPTS
    for day in range(limit + 2):
        env.clock["now"] = _ts("2026-12-16T06:00:00") + timedelta(days=day)
        env.age_failures(hours=24)
        assert env.run() == 0

    failure = env.state().failure(1)
    assert failure["attempts"] == limit and failure["gave_up"] == 1
    assert env.fake.ingest_calls.count(1) == limit
    assert env.statuses[-1]["gave_up"] == 1

    env.fake.failing[1] = 0
    env.clock["now"] += timedelta(days=1)
    assert env.run("--retry-gave-up") == 0
    assert 1 in env.in_db() and env.state().failure(1) is None


def test_systemic_failure_returns_nonzero_but_queues_reports(env):
    for rid in range(1, 5):
        env.fake.add(rid, created="2026-12-15T09:00:00")
        env.fake.failing[rid] = -1
    assert env.run() == 1
    assert env.state().failure_counts()["pending_retries"] == 4
    assert env.state().get_time("high_water_mark") == env.clock["now"]


def test_low_coverage_is_reported_in_status(env):
    for rid in range(1, 31):
        env.fake.add(rid, created="2026-12-15T09:00:00")
    for rid in range(1, 11):
        env.fake.failing[rid] = -1
    assert env.run() == 0
    status = env.statuses[-1]
    assert status["listed"] == 30 and status["coverage"] == pytest.approx(20 / 30, abs=1e-3)
    assert status["coverage"] < status["min_coverage"]


# ── backfill ─────────────────────────────────────────────────────────────────


def test_backfill_is_bounded_resumable_and_completes(env, monkeypatch):
    monkeypatch.setattr(env.di.time, "sleep", lambda s: None)
    env.fake.add(10, created="2026-12-10T09:00:00")
    env.fake.add(11, created="2026-12-11T09:00:00")
    env.fake.add(12, created="2026-12-12T09:00:00")
    env.fake.add(13, created="2026-12-13T09:00:00")

    assert env.run("--backfill", "--backfill-days", "7", "--backfill-max-reports", "2") == 0
    assert env.in_db() == {10, 11}
    cursor = env.state().get_time("backfill_cursor")
    assert cursor is not None and cursor <= _ts("2026-12-12T09:00:00")

    env.clock["now"] = _ts("2026-12-17T06:00:00")  # next day's run resumes
    assert env.run("--backfill", "--backfill-days", "7", "--backfill-max-reports", "2") == 0
    assert env.in_db() == {10, 11, 12, 13}

    env.fake.list_calls.clear()
    assert env.run("--backfill", "--backfill-days", "7", "--backfill-max-reports", "2") == 0
    assert env.fake.list_calls == []  # complete: no more API calls
    # The backfill end is fixed at its first run; the scheduled run owns later windows.
    assert env.state().get_time("backfill_end") == _ts("2026-12-16T06:00:00")
    assert env.state().get_time("high_water_mark") is None


def test_backfill_skips_present_reports_without_api_calls(env, monkeypatch):
    monkeypatch.setattr(env.di.time, "sleep", lambda s: None)
    env.fake.add(10, created="2026-12-10T09:00:00")
    assert env.run("--since", "2026-12-10") == 0
    assert env.in_db() == {10}
    env.fake.ingest_calls.clear()
    assert env.run("--backfill", "--backfill-days", "7") == 0
    assert env.fake.ingest_calls == []


def test_backfill_listing_failure_keeps_cursor(env, monkeypatch):
    monkeypatch.setattr(env.di.time, "sleep", lambda s: None)
    env.fake.listing_down = True
    assert env.run("--backfill", "--backfill-days", "7") == 1
    assert env.state().get_time("backfill_cursor") is None
