"""
Tests for the data-source registry (datasources/registry.py) and the admin
Sources endpoints.

The registry is the single declaration point for every external source, so
its invariants are load-bearing: unique keys, valid categories, resolvable
env names, and a health payload that never leaks secret values.
"""

import sqlite3

import pytest

from datasources import registry

# ── Registry invariants ─────────────────────────────────────────────────────

VALID_CATEGORIES = {"corpus", "statistics", "context", "media", "reference", "mcp"}


def test_registry_keys_unique_and_well_formed():
    keys = [s.key for s in registry.all_sources()]
    assert len(keys) == len(set(keys)), "duplicate source keys"
    for spec in registry.all_sources():
        assert spec.key and spec.key.islower(), spec.key
        assert spec.category in VALID_CATEGORIES, spec.category
        assert spec.label, spec.key
        # A keyless source must not demand auth env; a keyed one must name it.
        if spec.keyless:
            assert not spec.auth_env, spec.key
        else:
            assert spec.auth_env, spec.key


def test_get_source_lookup():
    assert registry.get_source("hdx") is not None
    assert registry.get_source("nope") is None


# ── Configuration state ─────────────────────────────────────────────────────


@pytest.fixture()
def clear_env(monkeypatch):
    """Blank every source env var so tests start from a known state."""
    import config as cfg

    for spec in registry.all_sources():
        for env_name in spec.env_names:
            existing = getattr(cfg, env_name, None)
            if isinstance(existing, bool):
                monkeypatch.setattr(cfg, env_name, False, raising=False)
            else:
                monkeypatch.setattr(cfg, env_name, "", raising=False)
            monkeypatch.delenv(env_name, raising=False)
    yield monkeypatch


def test_keyless_sources_always_configured(clear_env):
    status = {s["key"]: s for s in registry.status()}
    assert status["fts"]["configured"] is True
    assert status["gdacs"]["configured"] is True
    assert status["overpass"]["configured"] is True


def test_keyed_source_requires_env(clear_env):
    status = {s["key"]: s for s in registry.status()}
    assert status["hdx"]["configured"] is False
    assert "HDX_APP_IDENTIFIER" in status["hdx"]["missing_env"]

    import config as cfg

    clear_env.setattr(cfg, "HDX_APP_IDENTIFIER", "abc123", raising=False)
    status = {s["key"]: s for s in registry.status()}
    assert status["hdx"]["configured"] is True
    assert status["hdx"]["missing_env"] == []


def test_enable_env_gate_marks_disabled(clear_env):
    """GIEWS ships disabled even though it needs no key."""
    status = {s["key"]: s for s in registry.status()}
    giews = status["giews"]
    assert giews["configured"] is False
    assert giews["disabled_by"] == ["GIEWS_ENABLED"]

    import config as cfg

    clear_env.setattr(cfg, "GIEWS_ENABLED", True, raising=False)
    status = {s["key"]: s for s in registry.status()}
    assert status["giews"]["configured"] is True


def test_status_never_returns_secret_values(clear_env):
    """Only env *names* may appear — never their values."""
    import config as cfg

    clear_env.setattr(cfg, "HDX_APP_IDENTIFIER", "super-secret-identifier", raising=False)
    payload = registry.status()
    blob = repr(payload)
    assert "super-secret-identifier" not in blob


# ── Corpus stats ───────────────────────────────────────────────────────────


def test_corpus_stats_publisher_snapshot(tmp_path):
    db = tmp_path / "reliefweb.db"
    conn = sqlite3.connect(db)
    conn.executescript(
        """
        CREATE TABLE reports (
            report_id INTEGER PRIMARY KEY, title TEXT, date TEXT, source TEXT
        );
        INSERT INTO reports (report_id, title, date, source) VALUES
            (1, 'a', '2026-11-01', 'ReliefWeb'),
            (2, 'b', '2026-11-05', 'ReliefWeb'),
            (3, 'c', '2026-11-04', 'Other Org'),
            (4, 'd', '2026-11-03', NULL);
        """
    )
    conn.commit()
    conn.close()

    stats = registry.corpus_stats(str(db))
    assert stats["total_reports"] == 4
    # COUNT(DISTINCT source) ignores NULLs: two named publishers.
    assert stats["publishers_total"] == 2
    assert stats["latest_date"] == "2026-11-05"
    top = {row["name"]: row for row in stats["top_publishers"]}
    # reports.source is the PUBLISHING ORGANIZATION here (e.g. an org named
    # "ReliefWeb" that publishes through the ReliefWeb channel).
    assert top["ReliefWeb"] == {"name": "ReliefWeb", "count": 2, "latest_date": "2026-11-05"}
    assert top["Other Org"]["count"] == 1
    assert top["(unknown)"]["count"] == 1


def test_corpus_stats_missing_db_is_safe(tmp_path):
    stats = registry.corpus_stats(str(tmp_path / "does-not-exist.db"))
    assert stats["total_reports"] == 0
    assert stats["publishers_total"] == 0
    assert stats["top_publishers"] == []


# ── Health report ──────────────────────────────────────────────────────────


def test_only_reliefweb_feeds_the_corpus():
    feeders = [s.key for s in registry.all_sources() if s.feeds_corpus]
    assert feeders == ["reliefweb"]


def test_health_report_shape(clear_env):
    report = registry.health_report()
    assert set(report) == {"sources", "summary", "corpus", "mcp"}
    assert report["summary"]["total"] == len(registry.all_sources())
    assert report["summary"]["configured"] + report["summary"]["missing"] == report["summary"]["total"]
    assert isinstance(report["mcp"]["servers"], list)


# ── Admin endpoints ────────────────────────────────────────────────────────


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_admin_sources_endpoints(client):
    resp = client.get("/api/admin/sources")
    assert resp.status_code == 200
    data = resp.get_json()
    assert "sources" in data and "summary" in data

    resp = client.get("/api/admin/sources/hdx")
    assert resp.status_code == 200
    assert resp.get_json()["key"] == "hdx"

    resp = client.get("/api/admin/sources/not-a-source")
    assert resp.status_code == 404
