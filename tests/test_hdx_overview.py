"""Unit tests for HDXClient overview lifecycle, caching, rate-limit fail-fast, timeouts, and compact tool output."""

import asyncio
import importlib.util
import json
import sys
import time
import types
from unittest.mock import patch

import httpx

# reliefweb_api/__init__.py eagerly imports pdf_converter -> pypdf; provide a
# minimal stub only when running in a lean test environment without pypdf.
if "pypdf" not in sys.modules and importlib.util.find_spec("pypdf") is None:
    _pypdf_stub = types.ModuleType("pypdf")
    _pypdf_stub.PdfReader = object  # type: ignore[attr-defined]
    sys.modules["pypdf"] = _pypdf_stub

from reliefweb_api import hdx_tools
from reliefweb_api.hdx_client import HDXClient, HDXResult


def _mock_transport(call_log: list[str], delay_by_path: dict[str, float] | None = None):
    """Build an httpx.MockTransport that records requests and optionally delays specific endpoints."""
    delay_by_path = delay_by_path or {}

    async def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        call_log.append(f"{path}?{request.url.query.decode('utf-8', errors='ignore')}")
        for pattern, delay in delay_by_path.items():
            if pattern in path:
                await asyncio.sleep(delay)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "location_code": request.url.params.get("location_code")
                        or request.url.params.get("asylum_location_code")
                        or "SDN",
                        "population": 12345,
                        "reference_period_start": "2025-01-01T00:00:00",
                        "resource_hdx_id": "res-test-1",
                    }
                ]
            },
        )

    return httpx.MockTransport(_handler)


class TestClosedEventLoopSafety:
    """Verify AsyncClient is never reused across closed asyncio.run() loops."""

    def test_repeated_overview_sync_across_separate_event_loops(self, monkeypatch):
        """Calling get_country_overview_sync for multiple countries across separate asyncio.run() loops succeeds."""
        calls: list[str] = []
        transport = _mock_transport(calls)
        real_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real_async_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", _client_factory)

        client = HDXClient(
            app_identifier="dGVzdDp0ZXN0",
            rate_limit_requests=50,
            rate_limit_period=60.0,
        )

        # First country runs in event loop #1 (then closes loop #1)
        sdn = client.get_country_overview_sync("SDN")
        assert len(sdn) == 9
        assert all(r.success for r in sdn.values()), {k: r.error for k, r in sdn.items() if not r.success}

        # Second country runs in event loop #2 — must NOT fail with "Event loop is closed"
        syr = client.get_country_overview_sync("SYR")
        assert len(syr) == 9
        assert all(r.success for r in syr.values()), {k: r.error for k, r in syr.items() if not r.success}

        # 9 endpoints per country = 18 total HTTP calls
        assert len(calls) == 18

    def test_standalone_async_calls_recreate_client_across_closed_loops(self, monkeypatch):
        """Direct async calls across separate asyncio.run() loops recreate self._client cleanly."""
        calls: list[str] = []
        transport = _mock_transport(calls)
        real_async_client = httpx.AsyncClient

        def _client_factory(*args, **kwargs):
            kwargs["transport"] = transport
            return real_async_client(*args, **kwargs)

        monkeypatch.setattr(httpx, "AsyncClient", _client_factory)

        client = HDXClient(app_identifier="dGVzdDp0ZXN0", rate_limit_requests=20, rate_limit_period=60.0)

        r1 = asyncio.run(client.get_refugees("SDN", limit=5))
        first_client_id = id(client._client)
        r2 = asyncio.run(client.get_refugees("SYR", limit=5))
        second_client_id = id(client._client)

        assert r1.success is True
        assert r2.success is True
        assert first_client_id != second_client_id
        assert len(calls) == 2


class TestOverviewTTLCache:
    """Verify in-memory TTL caching for get_country_overview."""

    def test_repeat_overview_hits_cache_without_http_calls(self, monkeypatch):
        calls: list[str] = []
        transport = _mock_transport(calls)
        real_async_client = httpx.AsyncClient

        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real_async_client(*a, transport=transport, **kw))

        client = HDXClient(
            app_identifier="dGVzdDp0ZXN0",
            rate_limit_requests=20,
            rate_limit_period=60.0,
            overview_cache_ttl=900,
        )

        first = client.get_country_overview_sync("SDN")
        assert len(calls) == 9
        assert all(r.success for r in first.values())

        t0 = time.perf_counter()
        second = client.get_country_overview_sync("sdn")  # case-insensitive key
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert len(calls) == 9, "Second overview call for SDN should hit cache with 0 new HTTP calls"
        assert second is first
        assert elapsed_ms < 50.0

    def test_expired_cache_refetches(self, monkeypatch):
        calls: list[str] = []
        transport = _mock_transport(calls)
        real_async_client = httpx.AsyncClient

        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real_async_client(*a, transport=transport, **kw))

        client = HDXClient(
            app_identifier="dGVzdDp0ZXN0",
            rate_limit_requests=50,
            rate_limit_period=60.0,
            overview_cache_ttl=1,
        )

        client.get_country_overview_sync("SDN")
        assert len(calls) == 9

        # Backdate cache entry to simulate TTL expiry
        val, _ts = client.overview_cache._cache["SDN"]
        client.overview_cache._cache["SDN"] = (val, time.time() - 10)

        client.get_country_overview_sync("SDN")
        # Metadata availability is cached in self.cache (24h), so 8 non-metadata endpoints refetch
        assert len(calls) == 17


class TestRateLimitFailFastAndAsyncSleep:
    """Verify rate-limit never blocks event loop or hangs for 60s+."""

    def test_rate_limit_fails_fast_when_wait_exceeds_cap(self, monkeypatch):
        """When rate limit requires waiting ~60s (>3s cap), fail fast instead of hanging."""
        calls: list[str] = []
        transport = _mock_transport(calls)
        real_async_client = httpx.AsyncClient

        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real_async_client(*a, transport=transport, **kw))

        client = HDXClient(
            app_identifier="dGVzdDp0ZXN0",
            rate_limit_requests=2,
            rate_limit_period=60.0,
            max_rate_limit_wait=3.0,
        )

        async def _run():
            r1 = await client.get_refugees("SDN", limit=5)
            r2 = await client.get_idps("SDN", limit=5)
            t0 = time.perf_counter()
            r3 = await client.get_funding("SDN", limit=5)
            elapsed = time.perf_counter() - t0
            return r1, r2, r3, elapsed

        with patch("reliefweb_api.hdx_client.time.sleep") as mock_sleep:
            r1, r2, r3, elapsed = asyncio.run(_run())
            mock_sleep.assert_not_called()

        assert r1.success is True
        assert r2.success is True
        assert r3.success is False
        assert "rate limit" in (r3.error or "").lower()
        assert elapsed < 0.5, f"Rate-limited request should fail fast, took {elapsed:.2f}s"
        assert len(calls) == 2

    def test_short_rate_limit_uses_async_sleep_not_blocking_sleep(self, monkeypatch):
        """When wait_time <= max_rate_limit_wait, async path awaits asyncio.sleep and does NOT call time.sleep."""
        calls: list[str] = []
        transport = _mock_transport(calls)
        real_async_client = httpx.AsyncClient

        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real_async_client(*a, transport=transport, **kw))

        client = HDXClient(
            app_identifier="dGVzdDp0ZXN0",
            rate_limit_requests=1,
            rate_limit_period=0.08,
            max_rate_limit_wait=3.0,
        )

        async def _run():
            r1 = await client.get_refugees("SDN", limit=5)
            r2 = await client.get_idps("SDN", limit=5)
            return r1, r2

        with patch("reliefweb_api.hdx_client.time.sleep") as mock_sleep:
            r1, r2 = asyncio.run(_run())
            mock_sleep.assert_not_called()

        assert r1.success is True
        assert r2.success is True
        assert len(calls) == 2


class TestOverviewWallClockTimeout:
    """Verify get_country_overview enforces overall wall-clock timeout."""

    def test_slow_endpoint_times_out_cleanly_preserving_fast_results(self, monkeypatch):
        calls: list[str] = []
        transport = _mock_transport(calls, delay_by_path={"/coordination-context/conflict-events": 5.0})
        real_async_client = httpx.AsyncClient

        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real_async_client(*a, transport=transport, **kw))

        client = HDXClient(
            app_identifier="dGVzdDp0ZXN0",
            rate_limit_requests=50,
            rate_limit_period=60.0,
            overview_timeout=0.15,
        )

        t0 = time.perf_counter()
        result = client.get_country_overview_sync("SDN")
        elapsed = time.perf_counter() - t0

        assert elapsed < 1.0, f"Overview should respect overview_timeout, took {elapsed:.2f}s"
        assert result["conflict"].success is False
        assert "timed out" in (result["conflict"].error or "").lower()
        assert result["refugees"].success is True
        assert result["funding"].success is True
        # Timed-out overview must NOT be cached
        assert client.overview_cache.get("SDN") is None


class TestCompactOverviewToolOutput:
    """Verify hdx_get_country_overview returns compact, cited JSON under 8K chars."""

    def test_massive_overview_is_compacted_under_8k_with_citations(self, monkeypatch):
        from sightline_read import indicators

        # No FTS appeal rows in the store: the HDX rows in this overview are the only funding source
        monkeypatch.setattr(indicators, "appeal_funding", lambda *a, **k: {"appeals": [], "regional_appeals": []})
        large_overview = {
            "availability": HDXResult(
                success=True,
                tool="metadata_data-availability",
                count=100,
                data=[
                    {
                        "category": f"cat_{i % 6}",
                        "subcategory": f"sub_{i % 15}",
                        "admin_level": 1,
                        "hapi_updated_date": "2025-05-01T00:00:00",
                    }
                    for i in range(100)
                ],
            ),
            "refugees": HDXResult(
                success=True,
                tool="affected-people_refugees-persons-of-concern",
                count=200,
                data=[
                    {
                        "origin_location_code": "SDN",
                        "asylum_location_code": "TCD",
                        "population_group": "REF",
                        "population": 10000 + i,
                        "reference_period_start": "2025-01-01T00:00:00" if i < 100 else "2024-01-01T00:00:00",
                        "resource_hdx_id": "unhcr-ref-2025",
                        "provider_admin1_name": "Verbose redundant field " * 5,
                    }
                    for i in range(200)
                ],
            ),
            "idps": HDXResult(
                success=True,
                tool="affected-people_idps",
                count=10,
                data=[
                    {
                        "admin1_name": f"State {i}",
                        "population": 500000 + i * 1000,
                        "reference_period_start": "2025-02-01T00:00:00",
                        "resource_hdx_id": "iom-dtm-2025",
                    }
                    for i in range(10)
                ],
            ),
            "funding": HDXResult(
                success=True,
                tool="coordination-context_funding",
                count=10,
                data=[
                    {
                        "appeal_name": f"Sudan HRP 2025 Component {i}",
                        "requirements_usd": 100_000_000,
                        "funding_usd": 25_000_000,
                        "reference_period_start": "2025-01-01T00:00:00",
                        "resource_hdx_id": "ocha-fts-2025",
                    }
                    for i in range(10)
                ],
            ),
            "conflict": HDXResult(
                success=True,
                tool="coordination-context_conflict-events",
                count=10,
                data=[
                    {
                        "event_type": "Battles",
                        "events": 20,
                        "fatalities": 50,
                        "admin1_name": f"Region {i}",
                        "reference_period_start": "2025-03-01T00:00:00",
                        "resource_hdx_id": "acled-2025",
                    }
                    for i in range(10)
                ],
            ),
            "population": HDXResult(
                success=True,
                tool="geography-infrastructure_baseline-population",
                count=10,
                data=[
                    {
                        "admin1_name": f"State {i}",
                        "population": 2_000_000,
                        "reference_period_start": "2025-01-01T00:00:00",
                        "resource_hdx_id": "cod-ps-2025",
                    }
                    for i in range(10)
                ],
            ),
            "food_security": HDXResult(
                success=True,
                tool="food-security-nutrition-poverty_food-security",
                count=10,
                data=[
                    {
                        "ipc_phase": "4",
                        "population_in_phase": 750_000,
                        "admin1_name": f"State {i}",
                        "reference_period_start": "2025-04-01T00:00:00",
                        "resource_hdx_id": "ipc-2025",
                    }
                    for i in range(10)
                ],
            ),
            "operational_presence": HDXResult(
                success=True,
                tool="coordination-context_operational-presence",
                count=10,
                data=[
                    {
                        "org_acronym": f"ORG{i}",
                        "org_name": f"Humanitarian Partner {i}",
                        "sector_name": "Food Security",
                        "admin1_name": f"State {i}",
                        "reference_period_start": "2025-01-01T00:00:00",
                        "resource_hdx_id": "ocha-3w-2025",
                    }
                    for i in range(10)
                ],
            ),
            "national_risk": HDXResult(
                success=True,
                tool="coordination-context_national-risk",
                count=1,
                data=[
                    {
                        "risk_class": "Very High",
                        "global_rank": 3,
                        "overall_risk": 7.9,
                        "reference_period_start": "2025-01-01T00:00:00",
                        "resource_hdx_id": "inform-2025",
                    }
                ],
            ),
        }

        class _StubHDX:
            def get_country_overview_sync(self, code: str):
                return large_overview

        monkeypatch.setattr(hdx_tools, "_hdx_client", _StubHDX())

        raw_out = hdx_tools.hdx_get_country_overview.invoke({"country_code": "sdn"})

        # Strictly compact (no pretty-print indentation) and under 8K chars
        assert "\n  " not in raw_out
        assert len(raw_out) < 8000, f"Expected compact overview <8000 chars, got {len(raw_out)}"

        parsed = json.loads(raw_out)
        assert parsed["country_code"] == "SDN"
        assert "HDX HAPI" in parsed["source"]
        assert "location_code=SDN" in parsed["source_url"]

        # Exact numbers & latest-period totals preserved (no double-counting of 2024 refugee rows)
        expected_2025_refugees = sum(10000 + i for i in range(100))
        assert parsed["summary"]["refugees_total"] == expected_2025_refugees
        assert parsed["summary"]["refugees_period"] == "2025-01-01"
        # Funding is listed per appeal (never summed): first 5 of the 10 HDX rows, the rest counted as omitted
        assert "funding_required_usd" not in parsed["summary"]
        assert "funding_funded_usd" not in parsed["summary"]
        assert "funding_pct" not in parsed["summary"]
        assert len(parsed["summary"]["funding_by_appeal"]) == 5
        assert parsed["summary"]["funding_appeals_omitted"] == 5
        assert {r["source"] for r in parsed["summary"]["funding_by_appeal"]} == {"hdx"}
        assert {r["required_usd"] for r in parsed["summary"]["funding_by_appeal"]} == {100_000_000.0}
        assert parsed["categories"]["funding"]["rows"] == []
        assert "funding_by_appeal" in parsed["categories"]["funding"]["note"]
        assert parsed["summary"]["conflict_events_total"] == 200
        assert parsed["summary"]["conflict_fatalities_total"] == 500
        assert parsed["summary"]["risk_class"] == "Very High"

        # Categories preserve record counts, capped rows, and org/source citations
        assert parsed["categories"]["refugees"]["record_count"] == 200
        assert len(parsed["categories"]["refugees"]["rows"]) <= 5
        assert "ORG0" in parsed["categories"]["operational_presence"]["orgs"]
        assert "Food Security" in parsed["categories"]["operational_presence"]["sectors"]

    def test_partial_category_failure_uses_status_error_and_does_not_trigger_retry(self, monkeypatch):
        from agent.tool_resilience import invoke_tool, looks_like_tool_error, reset_for_tests

        reset_for_tests()
        partial_overview = {
            "refugees": HDXResult(
                success=True,
                tool="affected-people_refugees-persons-of-concern",
                count=1,
                data=[{"population": 50000, "reference_period_start": "2025-01-01T00:00:00"}],
            ),
            "conflict": HDXResult(
                success=False,
                tool="coordination-context_conflict-events",
                error="Rate limit exceeded (429)",
            ),
        }

        calls = 0

        class _StubHDX:
            def get_country_overview_sync(self, code: str):
                nonlocal calls
                calls += 1
                return partial_overview

        monkeypatch.setattr(hdx_tools, "_hdx_client", _StubHDX())

        raw_out = invoke_tool(hdx_tools.hdx_get_country_overview, {"country_code": "sdn"})
        parsed = json.loads(raw_out)

        assert calls == 1, "Partial 1/2 overview must not trigger 3x retry amplification"
        assert "success" not in parsed
        assert parsed["categories"]["conflict"] == {"status": "error", "error": "Rate limit exceeded (429)"}
        assert "success" not in parsed["categories"]["conflict"]
        assert parsed["categories"]["refugees"]["success"] is True
        assert looks_like_tool_error(raw_out) is False

    def test_all_categories_failed_sets_top_level_success_false(self, monkeypatch):
        from agent.tool_resilience import looks_like_tool_error

        all_failed = {
            "refugees": HDXResult(success=False, tool="refugees", error="timeout"),
            "conflict": HDXResult(success=False, tool="conflict", error="rate limit"),
        }

        class _StubHDX:
            def get_country_overview_sync(self, code: str):
                return all_failed

        monkeypatch.setattr(hdx_tools, "_hdx_client", _StubHDX())

        raw_out = hdx_tools.hdx_get_country_overview.invoke({"country_code": "sdn"})
        parsed = json.loads(raw_out)

        assert parsed["success"] is False
        assert "All 2 HDX overview categories failed" in parsed["error"]
        assert parsed["categories"]["refugees"] == {"status": "error", "error": "timeout"}
        assert parsed["categories"]["conflict"] == {"status": "error", "error": "rate limit"}
        assert looks_like_tool_error(raw_out) is True
