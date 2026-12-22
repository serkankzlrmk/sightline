"""A09 Milestones 2 & 3 tests: Country Map verified indicator layer & Proposal Studio context."""

from __future__ import annotations

import pytest


@pytest.fixture()
def seeded_indicators_db(tmp_path, monkeypatch):
    """Isolated indicators.db with observed (>0), observed (0), admin1 sub-row, and missing country."""
    import datasources.indicators as ind
    from blueprints.public_bp import _clear_map_indicator_cache

    db_file = tmp_path / "indicators_a09.db"
    ind.configure(str(db_file))
    ind.reset_schema_cache()
    _clear_map_indicator_cache()

    points = [
        ind.IndicatorPoint(
            source="iom_dtm",
            source_tier="tier_1_core",
            indicator="dtm_idp_caseload",
            country_iso3="SDN",
            admin_pcode="",
            value=10_500_000.0,
            unit="people",
            measure_type="stock",
            as_of_date="2026-11-15",
            round="R14",
        ),
        # Admin1 sub-row must NOT be double-counted in national map totals
        ind.IndicatorPoint(
            source="iom_dtm",
            source_tier="tier_1_core",
            indicator="dtm_idp_caseload",
            country_iso3="SDN",
            admin_pcode="SD01",
            value=2_100_000.0,
            unit="people",
            measure_type="stock",
            as_of_date="2026-11-15",
            round="R14",
        ),
        # Explicit observed zero — MUST be distinguished from no_observation
        ind.IndicatorPoint(
            source="iom_dtm",
            source_tier="tier_1_core",
            indicator="dtm_idp_caseload",
            country_iso3="TCD",
            admin_pcode="",
            value=0.0,
            unit="people",
            measure_type="stock",
            as_of_date="2026-11-10",
            round="R09",
        ),
    ]
    ind.store_points(points)
    yield db_file
    _clear_map_indicator_cache()


def test_country_layer_distinguishes_no_observation_from_zero_and_matches_direct_reads(seeded_indicators_db):
    from datasources import latest_indicators
    from sightline_read.indicators import country_layer_summary

    res = country_layer_summary(
        layer="dtm_idp_caseload",
        countries=[("Sudan", "SDN"), ("Chad", "TCD"), ("Yemen", "YEM")],
    )
    by_iso = {c["iso3"]: c for c in res["countries"]}

    # Sudan: observed positive value, national-only (admin1 SD01 excluded)
    assert by_iso["SDN"]["status"] == "observed"
    assert by_iso["SDN"]["value"] == 10_500_000.0
    assert by_iso["SDN"]["source"] == "iom_dtm"
    assert by_iso["SDN"]["tier"] == "tier_1_core"
    assert by_iso["SDN"]["as_of_date"] == "2026-11-15"

    # Chad: explicit observed zero (NOT no_observation)
    assert by_iso["TCD"]["status"] == "observed"
    assert by_iso["TCD"]["value"] == 0.0

    # Yemen: missing observation (NOT zero)
    assert by_iso["YEM"]["status"] == "no_observation"
    assert by_iso["YEM"]["value"] is None

    # Parity check against direct indicator store reads (national rows only)
    direct = [r for r in latest_indicators(indicator="dtm_idp_caseload", limit=500) if not r.get("admin_pcode")]
    direct_total = sum(float(r["value"]) for r in direct)
    assert res["summary"]["observed_count"] == 2
    assert res["summary"]["no_observation_count"] == 1
    assert res["summary"]["observed_total"] == direct_total


def test_map_indicators_endpoint_cache_metrics_and_hide_flag(seeded_indicators_db, monkeypatch):
    import config
    import server

    client = server.app.test_client()

    # Cold request
    r1 = client.get("/api/map/indicators?layer=dtm_idp_caseload")
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1["cache"]["hit"] is False
    assert d1["metrics"]["payload_bytes"] > 0
    assert d1["metrics"]["latency_ms"] >= 0
    assert d1["summary"]["observed_count"] == 2

    # Warm request (cache hit)
    r2 = client.get("/api/map/indicators?layer=dtm_idp_caseload")
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2["cache"]["hit"] is True

    # Invalid layer returns 400 with available_layers
    r_bad = client.get("/api/map/indicators?layer=does_not_exist")
    assert r_bad.status_code == 400
    assert "available_layers" in r_bad.get_json()

    # Independently hideable via MAP_INDICATOR_LAYER_ENABLED=False
    monkeypatch.setattr(config, "MAP_INDICATOR_LAYER_ENABLED", False)
    r_hidden = client.get("/api/map/indicators?layer=dtm_idp_caseload")
    assert r_hidden.status_code == 404
    assert r_hidden.get_json()["enabled"] is False


def test_proposal_context_endpoint_auth_parity_and_fail_soft(seeded_indicators_db, monkeypatch):
    import auth
    import server
    from sightline_read import briefs as sr_briefs

    client = server.app.test_client()

    # Requires auth when not in dev bypass
    monkeypatch.setattr(auth, "_dev_mode", lambda: False)
    r_unauth = client.get("/api/proposal/context/SDN")
    assert r_unauth.status_code == 401

    # Authenticated parity check
    monkeypatch.setattr(auth, "_dev_mode", lambda: True)
    r_ok = client.get("/api/proposal/context/SDN")
    assert r_ok.status_code == 200
    body = r_ok.get_json()
    assert body["ok"] is True
    assert body["contract_version"] == "a09.proposal_context.v1"
    assert body["country_iso3"] == "SDN"
    assert any(p["indicator"] == "dtm_idp_caseload" and p["value"] == 10_500_000.0 for p in body["indicators"])

    # Invalid ISO3 rejected cleanly
    assert client.get("/api/proposal/context/12").status_code == 400

    # Fail-soft guarantee: broken provider NEVER raises 500 or blocks editing
    from sightline_read import indicators as sr_ind

    monkeypatch.setattr(sr_ind, "series", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("upstream down")))
    degraded = sr_briefs.proposal_country_context("SDN")
    assert degraded["ok"] is True
    assert degraded["degraded"] is True
    assert any("indicators_unavailable:RuntimeError" in w for w in degraded["warnings"])


def test_country_layer_default_list_keeps_observed_countries_past_the_limit(seeded_indicators_db):
    import datasources.indicators as ind
    from sightline_read.indicators import country_layer_summary

    # Fiji sits after the first 100 map entries, so a plain map-order cut would drop it.
    ind.store_points(
        [
            ind.IndicatorPoint(
                source="iom_dtm",
                source_tier="tier_1_core",
                indicator="dtm_idp_caseload",
                country_iso3="FJI",
                admin_pcode="",
                value=4_200.0,
                unit="people",
                measure_type="stock",
                as_of_date="2026-11-15",
                round="R01",
            )
        ]
    )
    res = country_layer_summary(layer="dtm_idp_caseload")
    entries = res["countries"]
    assert len(entries) <= 100
    observed = [c["iso3"] for c in entries if c["status"] == "observed"]
    assert set(observed) == {"SDN", "TCD", "FJI"}
    # Observed countries come first, so they are never cut from the default list.
    assert [c["status"] for c in entries[: len(observed)]] == ["observed"] * len(observed)
    fiji = next(c for c in entries if c["iso3"] == "FJI")
    assert fiji["value"] == 4_200.0
