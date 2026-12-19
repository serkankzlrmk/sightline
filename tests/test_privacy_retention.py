"""Retention periods disclosed on /privacy are enforced (observability.privacy_retention)."""

from __future__ import annotations

import sqlite3
import time

from observability import privacy_retention as pr

NOW = 1_800_000_000.0
DAY = 86400


def _chats_db(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE chats (id TEXT PRIMARY KEY, uid TEXT, title TEXT, created REAL);
        CREATE TABLE chat_messages (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT, role TEXT, content TEXT, ts REAL);
        CREATE TABLE rate_limits (uid TEXT PRIMARY KEY, date TEXT, count INTEGER);
        CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, uid TEXT, event TEXT, props TEXT, session TEXT);
        CREATE TABLE guest_usage (guest_id TEXT PRIMARY KEY, messages INTEGER, first_at REAL, last_at REAL, ip_hash TEXT);
        """
    )
    return conn


def test_chats_db_purges_only_expired_rows(tmp_path):
    path = tmp_path / "chats.db"
    conn = _chats_db(path)
    conn.executemany(
        "INSERT INTO events (ts, uid, event, props, session) VALUES (?, 'u', ?, '{}', '')",
        [
            (NOW - 100 * DAY, "chat_message_sent"),  # expired
            (NOW - 10 * DAY, "chat_message_sent"),  # kept
            (NOW - 100 * DAY, "audit:set_role"),  # audit: kept until 365 days
            (NOW - 400 * DAY, "audit:set_role"),  # expired audit
        ],
    )
    conn.executemany(
        "INSERT INTO guest_usage VALUES (?, 1, ?, ?, 'h')",
        [("old", NOW - 120 * DAY, NOW - 100 * DAY), ("new", NOW - DAY, NOW - DAY)],
    )
    conn.executemany(
        "INSERT INTO rate_limits VALUES (?, ?, 1)",
        [("stale", "2026-01-01"), ("today", time.strftime("%Y-%m-%d", time.gmtime(NOW)))],
    )
    conn.executemany(
        "INSERT INTO chats VALUES (?, ?, 't', ?)",
        [
            ("g-old", "guest-abc", NOW - 40 * DAY),  # unclaimed guest chat: deleted
            ("g-new", "guest-abc", NOW - 5 * DAY),  # recent guest chat: kept
            ("u-old", "user-1", NOW - 900 * DAY),  # signed-in user chat: never time-limited
        ],
    )
    conn.executemany(
        "INSERT INTO chat_messages (chat_id, role, content, ts) VALUES (?, 'user', 'x', 0)",
        [("g-old",), ("g-new",), ("u-old",)],
    )
    conn.commit()
    conn.close()

    out = pr.purge_chats_db(path, events_days=90, audit_days=365, guest_usage_days=90, guest_chat_days=30, now=NOW)
    assert out == {"events": 1, "audit_events": 1, "guest_usage": 1, "rate_limits": 1, "guest_chats": 1}

    conn = sqlite3.connect(path)
    assert sorted(r[0] for r in conn.execute("SELECT id FROM chats")) == ["g-new", "u-old"]
    assert sorted(r[0] for r in conn.execute("SELECT chat_id FROM chat_messages")) == ["g-new", "u-old"]
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2
    assert [r[0] for r in conn.execute("SELECT guest_id FROM guest_usage")] == ["new"]
    assert [r[0] for r in conn.execute("SELECT uid FROM rate_limits")] == ["today"]
    conn.close()


def test_missing_databases_are_skipped_not_created(tmp_path):
    missing = tmp_path / "nope.db"
    assert (
        pr.purge_chats_db(missing, events_days=90, audit_days=365, guest_usage_days=90, guest_chat_days=30, now=NOW)[
            "skipped"
        ]
        == "missing"
    )
    assert pr.purge_mcp_events_db(missing, days=90, now=NOW)["skipped"] == "missing"
    assert pr.purge_leads_db(missing, days=730, now=NOW)["skipped"] == "missing"
    assert not missing.exists()


def test_mcp_events_and_quota_counters_expire(tmp_path):
    path = tmp_path / "mcp_events.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE mcp_events (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, day TEXT, uid TEXT, tool TEXT);
        CREATE TABLE mcp_quota_daily (uid TEXT, day TEXT, grp TEXT, used INTEGER, PRIMARY KEY (uid, day, grp));
        """
    )
    conn.executemany(
        "INSERT INTO mcp_events (ts, day, uid, tool) VALUES (?, '', 'u', 't')",
        [(NOW - 91 * DAY,), (NOW - DAY,)],
    )
    conn.executemany(
        "INSERT INTO mcp_quota_daily VALUES ('u', ?, 'index', 1)",
        [(time.strftime("%Y-%m-%d", time.gmtime(NOW - 120 * DAY)),), (time.strftime("%Y-%m-%d", time.gmtime(NOW)),)],
    )
    conn.commit()
    conn.close()
    assert pr.purge_mcp_events_db(path, days=90, now=NOW) == {"mcp_events": 1, "mcp_quota_daily": 1}


def test_leads_expire_after_window(tmp_path):
    path = tmp_path / "growth.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, email TEXT, created_at REAL, updated_at REAL)")
    conn.executemany(
        "INSERT INTO leads (email, created_at, updated_at) VALUES (?, ?, ?)",
        [("old@example.org", NOW - 800 * DAY, NOW - 800 * DAY), ("new@example.org", NOW - DAY, NOW - DAY)],
    )
    conn.commit()
    conn.close()
    assert pr.purge_leads_db(path, days=730, now=NOW) == {"leads": 1}


def test_zero_days_disables_a_step(tmp_path):
    path = tmp_path / "growth.db"
    sqlite3.connect(path).execute("CREATE TABLE leads (id INTEGER PRIMARY KEY, updated_at REAL)").connection.commit()
    assert pr.purge_leads_db(path, days=0, now=NOW) == {"leads": 0}


def test_mcp_audit_prunes_its_own_db(tmp_path):
    from mcp_server import audit

    audit.configure(str(tmp_path / "mcp_events.db"))
    try:
        audit.log_event(uid="u", tool="search_evidence")
        conn = sqlite3.connect(audit.db_path())
        conn.execute(
            "INSERT INTO mcp_events (ts, day, uid, tool) VALUES (?, '2000-01-01', 'u', 'old')",
            (time.time() - 200 * DAY,),
        )
        conn.commit()
        conn.close()
        assert audit.prune(days=90) == {"mcp_events": 1, "mcp_quota_daily": 0}
        conn = sqlite3.connect(audit.db_path())
        assert [r[0] for r in conn.execute("SELECT tool FROM mcp_events")] == ["search_evidence"]
        conn.close()
    finally:
        audit.configure("")
