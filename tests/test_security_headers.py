"""Security header and CSP regression tests."""

import pytest

RETIRED_AD_DOMAINS = (
    "pagead2.googlesyndication.com",
    "googleads.g.doubleclick.net",
    "tpc.googlesyndication.com",
    "adservice.google.com",
    "googlesyndication.com",
    "doubleclick.net",
)


@pytest.mark.parametrize("debug_mode", [False, True])
def test_csp_excludes_retired_adsense_and_doubleclick_domains(monkeypatch, debug_mode):
    """Both production and dev CSP headers must omit retired AdSense/DoubleClick hosts."""
    import server

    monkeypatch.setattr(server, "SERVER_DEBUG", debug_mode)
    server.app.config["TESTING"] = True
    client = server.app.test_client()

    resp = client.get("/status")
    assert resp.status_code == 200
    csp = resp.headers.get("Content-Security-Policy", "")
    assert csp, "Content-Security-Policy header missing"
    for domain in RETIRED_AD_DOMAINS:
        assert domain not in csp, f"Retired ad domain {domain!r} found in CSP (SERVER_DEBUG={debug_mode})"

    assert resp.headers.get("X-Content-Type-Options") == "nosniff"
    assert resp.headers.get("X-Frame-Options") == "SAMEORIGIN"
    assert resp.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
