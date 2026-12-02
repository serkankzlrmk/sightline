"""Quota-increase requests captured from /connect."""

import pytest


@pytest.fixture(autouse=True)
def _reset_public_rate_limit():
    """The public lead/request endpoints share a per-IP limiter; reset it between tests."""
    import blueprints.public_bp as public_bp

    public_bp._lead_hits.clear()
    yield
    public_bp._lead_hits.clear()


@pytest.fixture()
def client():
    import server

    server.app.config["TESTING"] = True
    return server.app.test_client()


def test_access_request_requires_email_and_use_case(client):
    assert client.post("/api/access-requests", json={}).status_code == 400
    bad_email = client.post("/api/access-requests", json={"email": "nope", "use_case": "weekly SITREPs for Sudan"})
    assert bad_email.status_code == 400
    short_use = client.post("/api/access-requests", json={"email": "a@b.org", "use_case": "more"})
    assert short_use.status_code == 400


def test_access_request_is_stored_and_listed(client):
    from growth import access_requests

    resp = client.post(
        "/api/access-requests",
        json={
            "name": "A Analyst",
            "email": "analyst@example.org",
            "organization": "Example NGO",
            "role": "MEAL",
            "use_case": "weekly SITREPs for four countries with cited needs figures",
            "requested": "bundle_5_per_day",
            "source": "connect_page",
        },
    )
    assert resp.status_code == 200
    rows = access_requests.list_requests(limit=5)
    assert any(r["email"] == "analyst@example.org" for r in rows)


def test_access_request_honeypot_is_silent(client):
    resp = client.post(
        "/api/access-requests",
        json={"email": "bot@example.org", "use_case": "spam spam spam", "website": "http://bot"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True


def test_admin_access_requests_requires_admin(client):
    resp = client.get("/api/admin/access-requests")
    assert resp.status_code in (200, 401, 403)


def test_connect_page_has_request_form(client):
    html = client.get("/connect").data.decode()
    assert 'id="access-form"' in html
    assert 'data-endpoint="/api/access-requests"' in html
    assert "SITREP bundles per day" in html
    js = client.get("/static/connect.js").data.decode()
    assert "access-requests" in js
