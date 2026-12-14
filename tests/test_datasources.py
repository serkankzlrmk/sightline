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
    """Blank every source env var so tests start from a known state.

    The registry resolves configuration from the environment only (it must not
    import the product config, which is also what the MCP service relies on).
    """
    for spec in registry.all_sources():
        for env_name in spec.env_names:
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

    clear_env.setenv("HDX_APP_IDENTIFIER", "abc123")
    status = {s["key"]: s for s in registry.status()}
    assert status["hdx"]["configured"] is True
    assert status["hdx"]["missing_env"] == []


def test_enable_env_gate_marks_disabled(clear_env):
    """GIEWS ships disabled even though it needs no key."""
    status = {s["key"]: s for s in registry.status()}
    giews = status["giews"]
    assert giews["configured"] is False
    assert giews["disabled_by"] == ["GIEWS_ENABLED"]

    clear_env.setenv("GIEWS_ENABLED", "true")
    status = {s["key"]: s for s in registry.status()}
    assert status["giews"]["configured"] is True


def test_status_never_returns_secret_values(clear_env):
    """Only env *names* may appear — never their values."""
    clear_env.setenv("HDX_APP_IDENTIFIER", "super-secret-identifier")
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


def test_registry_tiers_and_measures_are_valid():
    from datasources.registry import MEASURE_TYPES, TIERS

    for spec in registry.all_sources():
        assert spec.tier in TIERS, (spec.key, spec.tier)
        assert spec.measure_type in MEASURE_TYPES, (spec.key, spec.measure_type)
        assert spec.transport in ("rest", "mcp", "csv"), (spec.key, spec.transport)
    # Owner brief MVP sources are declared; IOM DTM is wired (phase 2 step 1),
    # the rest stay declared until their client lands.
    keys = {s.key for s in registry.all_sources()}
    for expected in ("iom_dtm", "unhcr_refugees_mcp", "copernicus_ems", "ioda", "imf_portwatch"):
        assert expected in keys
    assert registry.get_source("iom_dtm").integrated is True
    # Copernicus EMS activations are wired into the hourly hazard refresh.
    assert registry.get_source("copernicus_ems").integrated is True
    for declared in ("unhcr_refugees_mcp", "ioda", "imf_portwatch"):
        assert registry.get_source(declared).integrated is False


def test_integrated_and_declared_split(clear_env):
    report = registry.health_report()
    summary = report["summary"]
    assert summary["integrated"] + summary["declared"] == summary["total"]
    assert summary["integrated"] == len(registry.integrated_sources())


def test_health_report_shape(clear_env):
    report = registry.health_report()
    assert set(report) == {"sources", "summary", "corpus", "mcp", "indicators", "ingest_runs"}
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


# ── Indicator store (tiered, metadata-enforced numbers) ────────────────────


@pytest.fixture()
def ind(tmp_path, monkeypatch):
    """Isolated indicator DB for every test."""
    from datasources import indicators

    db = tmp_path / "indicators.db"
    monkeypatch.setattr(indicators, "db_path", lambda: str(db), raising=False)
    indicators.reset_schema_cache()
    yield indicators
    indicators.reset_schema_cache()


def _point(**kw):
    from datasources import IndicatorPoint

    base = dict(
        source="iom_dtm",
        indicator="idp_total",
        country_iso3="SDN",
        value=1000.0,
        unit="individuals",
        admin_pcode="SD01",
        measure_type="stock",
        source_tier="tier_1_core",
        as_of_date="2026-11-01",
        round="R12",
    )
    base.update(kw)
    return IndicatorPoint(**base)


def test_indicator_store_roundtrip(ind):
    res = ind.store_points([_point()])
    assert res == {"stored": 1, "skipped": 0}
    rows = ind.latest(country_iso3="SDN")
    assert len(rows) == 1
    assert rows[0]["value"] == 1000.0
    assert rows[0]["source_tier"] == "tier_1_core"
    assert rows[0]["measure_type"] == "stock"
    assert rows[0]["admin_pcode"] == "SD01"


def test_indicator_upsert_is_idempotent(ind):
    ind.store_points([_point(value=1000.0)])
    ind.store_points([_point(value=2500.0)])  # same identity → update
    rows = ind.latest(indicator="idp_total", country_iso3="SDN")
    assert len(rows) == 1
    assert rows[0]["value"] == 2500.0


def test_indicator_rounds_are_separate_identities(ind):
    """Different survey rounds must never collapse into one row."""
    ind.store_points(
        [
            _point(round="R11", as_of_date="2026-10-01", value=900.0),
            _point(round="R12", as_of_date="2026-11-01", value=1000.0),
        ]
    )
    rows = ind.latest(indicator="idp_total", country_iso3="SDN")
    assert {r["round"] for r in rows} == {"R11", "R12"}


def test_indicator_rejects_missing_metadata(ind):
    # unknown tier
    assert ind.store_points([_point(source_tier="trusted")]) == {"stored": 0, "skipped": 1}
    # unknown measure type
    assert ind.store_points([_point(measure_type="total")]) == {"stored": 0, "skipped": 1}
    # bad ISO3
    assert ind.store_points([_point(country_iso3="Sudan")]) == {"stored": 0, "skipped": 1}
    # bad date
    assert ind.store_points([_point(as_of_date="01/11/2026")]) == {"stored": 0, "skipped": 1}
    # missing source/indicator
    assert ind.store_points([_point(source="")]) == {"stored": 0, "skipped": 1}
    assert ind.latest() == []


def test_indicator_accepts_special_iso3(ind):
    assert ind.store_points([_point(country_iso3="WLD")])["stored"] == 1


def test_indicator_latest_prefers_newest_as_of(ind):
    ind.store_points(
        [
            _point(as_of_date="2026-09-01", value=10.0),
            _point(as_of_date="2026-11-01", value=30.0),
            _point(as_of_date="2026-10-01", value=20.0),
        ]
    )
    rows = ind.latest(indicator="idp_total", country_iso3="SDN")
    assert rows[0]["value"] == 30.0
    assert rows[0]["as_of_date"] == "2026-11-01"


def test_indicator_tier_filter_and_no_blending(ind):
    ind.store_points(
        [
            _point(source="iom_dtm", source_tier="tier_1_core", value=100.0),
            _point(source="gdelt", source_tier="tier_3_telemetry", value=9.0, measure_type="signal"),
        ]
    )
    tier1 = ind.latest(tier="tier_1_core")
    assert [r["source"] for r in tier1] == ["iom_dtm"]
    with pytest.raises(ValueError):
        ind.latest(tier="tier_9")


def test_indicator_summary_and_quality(ind):
    from datetime import date, timedelta

    recent = (date.today() - timedelta(days=5)).isoformat()
    ind.store_points(
        [
            _point(as_of_date=recent),
            _point(
                source="gdelt",
                source_tier="tier_3_telemetry",
                measure_type="signal",
                indicator="news_tone",
                value=-3.0,
                admin_pcode="",
            ),
            _point(
                source="legacy_src",
                # Not a registry source, so it needs its own citation URL
                # (provenance contract, datasources/provenance.py).
                source_url="https://example.org/legacy",
                indicator="new_displacements",
                measure_type="flow",
                unit="individuals",
                as_of_date="2020-01-01",
                value=500.0,
            ),
        ]
    )
    summary = ind.summary()
    assert summary["points"] == 3
    assert summary["by_tier"]["tier_1_core"] == 2
    assert summary["by_tier"]["tier_3_telemetry"] == 1
    assert summary["by_measure_type"]["flow"] == 1

    q = ind.quality_report(stale_days=30)
    assert q["missing_pcode_count"] == 1
    stale_sources = {s["source"] for s in q["stale_sources"]}
    # Freshness is per source: legacy_src's newest point is 2020 → stale;
    # iom_dtm's newest point is 2026-11 → fresh.
    assert "legacy_src" in stale_sources
    assert "iom_dtm" not in stale_sources
    assert q["tier_conflict_count"] >= 0


def test_indicator_quality_tier_conflicts(ind):
    """Same indicator/country/date from different tiers is flagged."""
    ind.store_points(
        [
            _point(source="iom_dtm", source_tier="tier_1_core", value=100.0, admin_pcode=""),
            _point(source="gdelt", source_tier="tier_3_telemetry", measure_type="signal", value=9.0, admin_pcode=""),
        ]
    )
    q = ind.quality_report()
    assert q["tier_conflict_count"] == 1
    assert q["tier_conflicts"][0]["indicator"] == "idp_total"


def test_admin_indicator_endpoints(client, ind):
    ind.store_points([_point()])
    resp = client.get("/api/admin/sources/indicators")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["summary"]["points"] == 1
    assert "quality" in data

    resp = client.get("/api/admin/sources/indicators/latest?country=SDN&tier=tier_1_core")
    assert resp.status_code == 200
    assert resp.get_json()["count"] == 1

    resp = client.get("/api/admin/sources/indicators/latest?tier=bogus")
    assert resp.status_code == 400
