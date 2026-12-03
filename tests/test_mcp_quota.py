"""
Tests for MCP quotas, cache, circuit breaker and audit (T5).

Quota/audit state lives in a temp `mcp_events.db`; no network, no FastMCP
transport needed — the gate is a plain store, which is exactly how it is unit
testable and how the tools call it.
"""

import json
import sqlite3

import pytest

from mcp_server import audit, quota


@pytest.fixture()
def store(tmp_path, monkeypatch):
    db = tmp_path / "mcp_events.db"
    monkeypatch.setattr(quota, "db_path", lambda: str(db), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(db), raising=False)
    quota.reset_schema_cache()
    audit.reset_schema_cache()
    yield {"db": db, "quota": quota, "audit": audit}
    quota.reset_schema_cache()
    audit.reset_schema_cache()


# ── Daily quota ────────────────────────────────────────────────────────────


def test_index_quota_enforced(store, monkeypatch):
    monkeypatch.setenv("MCP_QUOTA_FREE_INDEX", "3")
    q = store["quota"]
    for i in range(3):
        d = q.check_and_consume("u1", q.GROUP_INDEX)
        assert d.allowed, d
        assert d.used == i + 1
    denied = q.check_and_consume("u1", q.GROUP_INDEX)
    assert denied.allowed is False
    assert denied.reason == "quota"
    assert "used up" in denied.message


def test_live_quota_message_mentions_byok(store, monkeypatch):
    monkeypatch.setenv("MCP_QUOTA_FREE_LIVE", "1")
    q = store["quota"]
    assert q.check_and_consume("u1", q.GROUP_LIVE).allowed
    denied = q.check_and_consume("u1", q.GROUP_LIVE)
    assert denied.reason == "quota"
    assert "own API key" in denied.message


def test_quota_is_per_user(store, monkeypatch):
    monkeypatch.setenv("MCP_QUOTA_FREE_INDEX", "1")
    q = store["quota"]
    assert q.check_and_consume("u1", q.GROUP_INDEX).allowed
    assert not q.check_and_consume("u1", q.GROUP_INDEX).allowed
    assert q.check_and_consume("u2", q.GROUP_INDEX).allowed


def test_anonymous_is_rejected(store):
    d = store["quota"].check_and_consume("", store["quota"].GROUP_INDEX)
    assert d.allowed is False and d.reason == "unauthenticated"


def test_tier_limits_differ(store, monkeypatch):
    monkeypatch.setenv("MCP_QUOTA_FREE_INDEX", "2")
    monkeypatch.setenv("MCP_QUOTA_VERIFIED_INDEX", "10")
    q = store["quota"]
    for _ in range(2):
        assert q.check_and_consume("u1", q.GROUP_INDEX, tier="free").allowed
    assert not q.check_and_consume("u1", q.GROUP_INDEX, tier="free").allowed
    assert q.check_and_consume("u2", q.GROUP_INDEX, tier="verified_org").allowed


# ── Burst limit ────────────────────────────────────────────────────────────


def test_burst_limit_blocks_rapid_fire(store, monkeypatch):
    monkeypatch.setenv("MCP_BURST_LIMIT", "2")
    monkeypatch.setenv("MCP_BURST_WINDOW", "60")
    q = store["quota"]
    assert q.check_and_consume("u1", q.GROUP_INDEX).allowed
    assert q.check_and_consume("u1", q.GROUP_INDEX).allowed
    denied = q.check_and_consume("u1", q.GROUP_INDEX)
    assert denied.allowed is False
    assert denied.reason == "burst"
    assert "short window" in denied.message


def test_burst_is_per_user(store, monkeypatch):
    monkeypatch.setenv("MCP_BURST_LIMIT", "1")
    q = store["quota"]
    assert q.check_and_consume("u1", q.GROUP_INDEX).allowed
    assert not q.check_and_consume("u1", q.GROUP_INDEX).allowed
    assert q.check_and_consume("u2", q.GROUP_INDEX).allowed


def test_quota_denial_does_not_consume_burst_slot(store, monkeypatch):
    """A request denied by the daily quota must not eat a burst slot: the caller
    keeps seeing the actionable quota message, not the generic burst error."""
    monkeypatch.setenv("MCP_QUOTA_FREE_INDEX", "1")
    q = store["quota"]
    assert q.check_and_consume("u1", q.GROUP_INDEX).allowed
    denied = q.check_and_consume("u1", q.GROUP_INDEX)
    assert denied.reason == "quota"
    assert "used up" in denied.message

    conn = sqlite3.connect(str(store["db"]))
    slots = conn.execute("SELECT COUNT(*) FROM mcp_burst WHERE uid = 'u1'").fetchone()[0]
    conn.close()
    assert slots == 1  # only the allowed request recorded a burst slot


# ── Status ─────────────────────────────────────────────────────────────────


def test_status_reports_usage(store, monkeypatch):
    monkeypatch.setenv("MCP_QUOTA_FREE_INDEX", "5")
    q = store["quota"]
    q.check_and_consume("u1", q.GROUP_INDEX)
    q.check_and_consume("u1", q.GROUP_INDEX)
    status = q.status("u1", tier="free")
    assert status["quota"]["index"]["limit"] == 5
    assert status["quota"]["index"]["used"] == 2
    assert status["quota"]["index"]["remaining"] == 3
    assert status["burst"]["limit_per_minute"] >= 1
    assert status["resets_at"] == "00:00 UTC"


# ── Circuit breaker / upstream budget ──────────────────────────────────────


def test_upstream_budget_breaker_opens(store, monkeypatch):
    monkeypatch.setenv("MCP_BUDGET_NEWSAPI_DAILY", "2")
    q = store["quota"]
    assert q.consume_upstream("newsapi") is True
    assert q.consume_upstream("newsapi") is True
    # Budget exhausted -> breaker open, calls refused.
    assert q.consume_upstream("newsapi") is False
    assert q.upstream_budget("newsapi").state == "open"


def test_upstream_without_budget_never_blocks(store):
    q = store["quota"]
    for _ in range(5):
        assert q.consume_upstream("unconfigured") is True


# ── Cache ──────────────────────────────────────────────────────────────────


def test_ttl_cache_hits_and_expiry(store):
    cache = store["quota"].TTLCache(default_ttl=0.05)
    cache.set("k", "v")
    assert cache.get("k") == "v"
    import time

    time.sleep(0.08)
    assert cache.get("k") is None


def test_live_ttl_defaults(store):
    q = store["quota"]
    assert q.live_ttl("search_live_news") == 1800
    assert q.live_ttl("search_live_web") == 21600
    assert q.live_ttl("unknown_tool") == 1800


# ── Audit ──────────────────────────────────────────────────────────────────


def test_audit_logs_event_and_stats(store):
    a = store["audit"]
    a.log_event(
        uid="u1",
        tool="search_evidence",
        client="cl_1",
        args={"query": "cholera " * 30, "countries": ["SDN"], "limit": 5, "secret": "sk_live"},
        latency_ms=840,
        result_count=5,
        quota_group="index",
        status="ok",
    )
    a.log_event(uid="u2", tool="search_evidence", status="quota", quota_group="index")

    stats = a.stats(days=7)
    assert stats["by_tool"][0]["tool"] == "search_evidence"
    assert stats["quota_rejections"] == 1
    assert stats["p95_latency_ms"] >= 800

    conn = sqlite3.connect(store["db"])
    row = conn.execute(
        "SELECT args_summary, latency_ms, result_count, status FROM mcp_events ORDER BY id LIMIT 1"
    ).fetchone()
    conn.close()
    summary = json.loads(row[0])
    assert summary["query_len"] == len("cholera " * 30)
    assert "secret" not in summary  # allowlist drops unknown fields
    assert row[1] == 840 and row[2] == 5 and row[3] == "ok"


def test_audit_never_stores_tokens(store, monkeypatch):
    a = store["audit"]
    a.log_event(uid="u1", tool="x", args={"token": "Bearer secret-token", "query": "q"})
    conn = sqlite3.connect(store["db"])
    blob = conn.execute("SELECT args_summary FROM mcp_events").fetchone()[0]
    conn.close()
    assert "secret-token" not in blob


def test_audit_write_failure_does_not_raise(store, monkeypatch):
    monkeypatch.setattr(store["audit"], "db_path", lambda: "/proc/definitely/not/writable.db")
    store["audit"].reset_schema_cache()
    store["audit"].log_event(uid="u1", tool="x")  # must not raise


def test_summarize_args_shape():
    summary = audit.summarize_args({"query": "abc", "countries": ["SDN", "YEM"], "limit": 5, "unknown": "x"})
    assert summary["query_len"] == 3
    assert summary["countries"] == ["SDN", "YEM"]
    assert "unknown" not in summary


def test_admin_usage_endpoint(store, monkeypatch):
    """The admin view aggregates the audit table (no secrets, no chat content)."""
    import server

    monkeypatch.setattr(quota, "db_path", lambda: str(store["db"]), raising=False)
    monkeypatch.setattr(audit, "db_path", lambda: str(store["db"]), raising=False)
    store["audit"].log_event(uid="u1", tool="search_evidence", result_count=3)
    server.app.config["TESTING"] = True
    client = server.app.test_client()
    resp = client.get("/api/admin/mcp/usage?days=7")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["usage"]["by_tool"][0]["tool"] == "search_evidence"
    assert "index" in body["tier_limits"]["free"]


def test_generate_group_has_one_per_day_on_free(tmp_path, monkeypatch):
    """The SITREP bundle is free to serve (no server LLM) but capped at 1/day."""
    from mcp_server import quota

    monkeypatch.setattr(quota, "db_path", lambda: str(tmp_path / "events.db"), raising=False)
    quota.reset_schema_cache()
    limits = quota.tier_limits()
    assert limits["free"][quota.GROUP_GENERATE] == 1
    assert limits["verified_org"][quota.GROUP_GENERATE] >= 3
    assert limits["byok"][quota.GROUP_GENERATE] >= limits["free"][quota.GROUP_GENERATE]
    # Read limits are deliberately generous: local reads carry no upstream cost.
    assert limits["free"][quota.GROUP_INDEX] >= 500
    assert limits["free"][quota.GROUP_LIVE] >= 30

    first = quota.check_and_consume("uid-gen", quota.GROUP_GENERATE, tier="free")
    second = quota.check_and_consume("uid-gen", quota.GROUP_GENERATE, tier="free")
    assert first.allowed is True
    assert second.allowed is False
    assert "SITREP bundle quota" in (second.message or "")


def test_admin_tier_is_unlimited_and_unmetered(tmp_path, monkeypatch):
    """Operators are not metered at all: no daily count, no burst gate."""
    from mcp_server import quota

    monkeypatch.setattr(quota, "db_path", lambda: str(tmp_path / "events.db"), raising=False)
    quota.reset_schema_cache()
    for _ in range(50):
        decision = quota.check_and_consume("admin-uid", quota.GROUP_LIVE, tier=quota.TIER_ADMIN)
        assert decision.allowed is True
        assert decision.limit == 10**9
    # Nothing was consumed for the admin.
    snapshot = quota.status("admin-uid", tier=quota.TIER_ADMIN)
    assert snapshot["tier"] == quota.TIER_ADMIN
    assert snapshot["quota"]["live"]["used"] == 0
    assert snapshot["quota"]["generate"]["limit"] == 10**9


def test_admin_assigned_tier_raises_limits(tmp_path, monkeypatch):
    """An administrator assigns premium; the token still says free."""
    from mcp_server import quota

    monkeypatch.setattr(quota, "db_path", lambda: str(tmp_path / "events.db"), raising=False)
    quota.reset_schema_cache()
    assert quota.set_user_tier("uid-premium", quota.TIER_PREMIUM) is True
    decision = quota.check_and_consume("uid-premium", quota.GROUP_GENERATE, tier="free")
    assert decision.allowed is True
    assert decision.tier == quota.TIER_PREMIUM
    assert decision.limit == quota.tier_limits()[quota.TIER_PREMIUM][quota.GROUP_GENERATE]
    snapshot = quota.status("uid-premium", tier="free")
    assert snapshot["tier"] == quota.TIER_PREMIUM
    assert snapshot["quota"]["index"]["limit"] == quota.tier_limits()[quota.TIER_PREMIUM][quota.GROUP_INDEX]


def test_explicit_override_beats_tier_limit(tmp_path, monkeypatch):
    from mcp_server import quota

    monkeypatch.setattr(quota, "db_path", lambda: str(tmp_path / "events.db"), raising=False)
    quota.reset_schema_cache()
    assert quota.set_override("uid-override", quota.GROUP_GENERATE, 7) is True
    limits = quota.tier_limits()["free"]
    for i in range(7):
        assert quota.check_and_consume("uid-override", quota.GROUP_GENERATE, tier="free").allowed
    eighth = quota.check_and_consume("uid-override", quota.GROUP_GENERATE, tier="free")
    assert eighth.allowed is False
    assert eighth.limit == 7
    assert quota.clear_override("uid-override", quota.GROUP_GENERATE) is True
    assert (
        quota.check_and_consume("uid-override", quota.GROUP_GENERATE, tier="free").limit == limits[quota.GROUP_GENERATE]
    )


def test_unknown_tier_and_group_are_rejected(tmp_path, monkeypatch):
    from mcp_server import quota

    monkeypatch.setattr(quota, "db_path", lambda: str(tmp_path / "events.db"), raising=False)
    quota.reset_schema_cache()
    assert quota.set_user_tier("uid-x", "platinum") is False
    assert quota.set_override("uid-x", "nope", 5) is False
    assert quota.set_override("uid-x", quota.GROUP_INDEX, -1) is False


def test_admin_uid_env_is_unmetered(tmp_path, monkeypatch):
    """Operators are unmetered even when their token says free."""
    from mcp_server import quota

    monkeypatch.setattr(quota, "db_path", lambda: str(tmp_path / "events.db"), raising=False)
    quota.reset_schema_cache()
    monkeypatch.setenv("MCP_ADMIN_UIDS", "owner-uid, other-uid")
    d1 = quota.check_and_consume("owner-uid", quota.GROUP_GENERATE, tier="free")
    d2 = quota.check_and_consume("owner-uid", quota.GROUP_GENERATE, tier="free")
    assert d1.allowed and d2.allowed
    assert d1.limit == 10**9
    snapshot = quota.status("owner-uid", tier="free")
    assert snapshot["tier"] == quota.TIER_ADMIN
    assert snapshot["quota"]["generate"]["limit"] == 10**9
    # A non-listed user is still limited.
    assert quota.check_and_consume("someone", quota.GROUP_GENERATE, tier="free").limit == 1
