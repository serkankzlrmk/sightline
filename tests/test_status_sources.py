"""GET /api/status/sources and the /status freshness table."""

import json
from html import escape

import pytest

from datasources import freshness, indicators

SNAP = {
    "generated_at": "2026-12-07T12:00:00+00:00",
    "sources": [
        {
            "source": "fts",
            "label": "OCHA FTS",
            "tier": "tier_1_core",
            "status": "stale",
            "fetched_at": "2026-11-30T12:00:00+00:00",
            "age_s": 345600,
            "ttl_s": 86400,
            "hard_max_age_s": 259200,
            "latest_observation": "2026-11-29",
            "records": 42,
            "last_error_class": "",
        }
    ],
    "unavailable_stores": [],
}


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    freshness.reset_cache()
    yield server.app.test_client()
    freshness.reset_cache()


@pytest.fixture()
def snapshot(monkeypatch):
    monkeypatch.setattr(freshness, "cached_snapshot", lambda **_: SNAP)
    return SNAP


def test_status_sources_is_public_json(client, snapshot):
    resp = client.get("/api/status/sources")
    assert resp.status_code == 200
    assert resp.get_json()["sources"][0]["status"] == "stale"
    assert resp.headers["Cache-Control"] == "public, max-age=60"


def test_status_sources_entry_keys_are_whitelisted(client, tmp_path):
    indicators.configure(str(tmp_path / "ind.db"))
    try:
        freshness.reset_cache()
        entry_keys = {
            "source",
            "label",
            "tier",
            "status",
            "fetched_at",
            "age_s",
            "ttl_s",
            "hard_max_age_s",
            "latest_observation",
            "records",
            "last_error_class",
        }
        body = client.get("/api/status/sources").get_json()
        assert body["sources"]
        assert all(set(entry) == entry_keys for entry in body["sources"])
        assert "http" not in json.dumps(body)
    finally:
        indicators.configure("")


def test_status_sources_is_exempt_from_api_rate_limit(client, snapshot, monkeypatch):
    import server

    monkeypatch.setattr(server, "_check_api_rate_limit", lambda: (False, 0))
    assert client.get("/api/status/sources").status_code == 200
    # Control: a non-exempt /api route is still limited by the same stub.
    assert client.get("/api/auth/me").status_code == 429


def test_status_sources_degrades(client, monkeypatch):
    def boom(**_):
        raise RuntimeError("x")

    monkeypatch.setattr(freshness, "cached_snapshot", boom)
    resp = client.get("/api/status/sources")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body == {"generated_at": "", "sources": [], "unavailable_stores": ["freshness"]}


def test_status_page_renders_freshness_table(client, snapshot):
    html = client.get("/status").data.decode()
    assert "Data freshness" in html
    assert "OCHA FTS" in html
    assert "stale" in html
    assert "/api/status/sources" in html
    assert "/api/health" in html


def test_status_page_escapes_labels(client, monkeypatch):
    evil = {
        **SNAP,
        "sources": [{**SNAP["sources"][0], "label": "<script>x</script>"}],
    }
    monkeypatch.setattr(freshness, "cached_snapshot", lambda **_: evil)
    html = client.get("/status").data.decode()
    assert "&lt;script&gt;x&lt;/script&gt;" in html
    assert "<script>x</script>" not in html


@pytest.mark.parametrize(
    ("age_s", "expected"),
    [
        (None, "—"),
        (0, "<1 h"),
        (3599, "<1 h"),
        (3600, "1.0 h"),
        (5400, "1.5 h"),
        (172799, "48.0 h"),
        (172800, "2 d"),
        (345600, "4 d"),
    ],
)
def test_status_page_age_format(client, monkeypatch, age_s, expected):
    entry = {**SNAP["sources"][0], "age_s": age_s, "fetched_at": "" if age_s is None else "x"}
    monkeypatch.setattr(freshness, "cached_snapshot", lambda **_: {**SNAP, "sources": [entry]})
    html = client.get("/status").data.decode()
    assert f"<td>{escape(expected)}</td>" in html


def test_status_page_degrades_when_snapshot_raises(client, monkeypatch):
    def boom(**_):
        raise RuntimeError("x")

    monkeypatch.setattr(freshness, "cached_snapshot", boom)
    resp = client.get("/status")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "Freshness unavailable" in html
    assert "/api/health" in html
    assert "/api/status/sources" in html
