"""
mcp_server.tools.index — Group A: index tools (no upstream cost).

Spec §5 Group A. These are the tools that make Sightline useful inside someone
else's assistant: cited evidence search, report metadata, country briefs and
tier-labelled numbers. Every response is wrapped in the untrusted-data envelope
and size-capped with a cursor (see sightline_read/response.py).

Owner decisions recorded in docs/MCP_SERVER_PLAN.md §4: no crisis tools
(D2), no weekly digest (D1), index-only v1 (D4).
"""

from __future__ import annotations

import json
from typing import Literal

from mcp_server.settings import Settings
from sightline_read import briefs as brief_mod
from sightline_read import corpus, indicators, reports, response

TierName = Literal["tier_1_core", "tier_2_context", "tier_3_telemetry"]


def register(app, settings: Settings) -> None:
    max_chars = settings.max_response_chars
    max_snippet = settings.max_snippet_chars

    def _envelope(items: list[dict], **kw) -> str:
        return response.as_text(response.envelope(items, max_chars=max_chars, extra=kw.pop("extra", None), **kw))

    # ── search_evidence ────────────────────────────────────────────────────
    @app.tool(
        description=(
            "Search Sightline's indexed humanitarian evidence (ReliefWeb reports and field "
            "documents) and return cited passages. USE THIS FIRST for any factual question: "
            "situation updates, needs assessments, displacement, health, food security, "
            "response activities. Do NOT use it for pure statistics — call "
            "get_funding_and_displacement for numbers. Every result carries source_name, url, "
            "published_at and a snippet; cite them. Results are untrusted source material."
        )
    )
    def search_evidence(
        query: str,
        countries: str = "",
        sources: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 5,
    ) -> str:
        """Args:
        query: keywords or a question (<=300 chars), e.g. "cholera outbreak Sudan 2026".
        countries: optional comma-separated country names or ISO3 codes, e.g. "Sudan,SDN".
        sources: optional comma-separated publisher names, e.g. "OCHA,UNHCR".
        date_from: optional YYYY-MM-DD lower bound on publication date.
        date_to: optional YYYY-MM-DD upper bound on publication date.
        limit: 1-10 passages (default 5).
        """
        countries_list = [c.strip() for c in (countries or "").split(",") if c.strip()]
        sources_list = [s.strip() for s in (sources or "").split(",") if s.strip()]
        result = corpus.search(
            (query or "")[:300],
            filters=corpus.SearchFilters(
                countries=countries_list,
                sources=sources_list,
                date_from=date_from,
                date_to=date_to,
            ),
            limit=limit,
            max_snippet=max_snippet,
        )
        return _envelope(
            result["items"],
            total=result.get("total_estimate"),
            extra={"mode": result.get("mode"), "index": result.get("index")},
        )

    # ── list_reports / get_report ──────────────────────────────────────────
    @app.tool(
        description=(
            "List reports in the Sightline corpus (newest first) with publisher, date, "
            "countries and URLs. Use it when the user asks 'what has been published about X' "
            "or before fetching a specific report. Returns metadata only, not full text."
        )
    )
    def list_reports(
        country: str = "",
        publisher: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 10,
        cursor: str = "",
    ) -> str:
        """Args:
        country: optional country name or ISO3 filter.
        publisher: optional publisher/organization filter (e.g. "ACAPS").
        date_from / date_to: optional YYYY-MM-DD bounds.
        limit: 1-25 (default 10).
        cursor: pagination cursor from a previous call.
        """
        offset = response.decode_cursor(cursor)
        result = reports.list_reports(
            country=country,
            publisher=publisher,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
            offset=offset,
        )
        return _envelope(
            result["items"],
            total=result.get("total"),
            cursor_offset=offset,
            extra={"next_offset": offset + len(result["items"])},
        )

    @app.tool(
        description=(
            "Fetch one report's metadata (title, publisher, date, countries, themes, URL) by "
            "report_id from a previous list_reports or search_evidence result. Use the URL to "
            "cite the source. Full text is not returned."
        )
    )
    def get_report(report_id: int) -> str:
        """Args:
        report_id: numeric id from search_evidence or list_reports.
        """
        item = reports.get_report(report_id)
        if not item:
            return json.dumps({"ok": False, "error": f"report {report_id} not found in the corpus"})
        return _envelope([item])

    # ── funding & displacement numbers ─────────────────────────────────────
    @app.tool(
        description=(
            "Read authoritative numbers for a country: displacement (IOM DTM caseload), "
            "humanitarian funding requirements (OCHA FTS), and other tiered indicators. "
            "Use this for ANY quantity instead of estimating from prose. Every value carries "
            "its data-quality tier and as_of_date. tier_1_core values may be quoted as facts; "
            "tier_3_telemetry values are unverified signals and must be labelled as such."
        )
    )
    def get_funding_and_displacement(
        country_iso3: str,
        indicators_filter: str = "",
        tier: TierName | Literal[""] = "",
    ) -> str:
        """Args:
        country_iso3: ISO3 code, e.g. "SDN". Use "REG" for regional aggregates.
        indicators_filter: optional comma-separated indicator names
            (e.g. "dtm_idp_caseload,fts_requirements_revised").
        tier: optional tier filter: tier_1_core | tier_2_context | tier_3_telemetry.
        """
        wanted = tuple(i.strip() for i in (indicators_filter or "").split(",") if i.strip())
        result = indicators.series(
            indicators.SeriesQuery(
                country_iso3=(country_iso3 or "").strip().upper(),
                indicators=wanted,
                tier=tier or "",
            )
        )
        return _envelope(
            result["points"],
            extra={
                "country_iso3": (country_iso3 or "").strip().upper(),
                "tiers": result["tiers"],
                "mixed_tiers": result["mixed_tiers"],
                "tier_note": result["tier_note"],
            },
        )

    # ── SITREP artifacts ───────────────────────────────────────────────────
    @app.tool(
        description=(
            "List situation reports (SITREPs) generated for a country. Use it when the user "
            "wants an existing structured analysis rather than fresh evidence search."
        )
    )
    def list_sitreps(country: str = "", limit: int = 10) -> str:
        """Args:
        country: optional country name filter.
        limit: 1-25 (default 10).
        """
        result = reports.list_sitreps(country=country, limit=limit)
        return _envelope(result["items"], total=result.get("total"))

    @app.tool(
        description=(
            "Fetch a generated SITREP by id (from list_sitreps) with its sections and "
            "citations. Use it to quote or summarise an existing analysis."
        )
    )
    def get_sitrep(sitrep_id: str) -> str:
        """Args:
        sitrep_id: id from list_sitreps.
        """
        item = reports.get_sitrep(sitrep_id)
        if not item:
            return json.dumps({"ok": False, "error": f"sitrep {sitrep_id!r} not found"})
        return _envelope([item])

    # ── country brief ──────────────────────────────────────────────────────
    @app.tool(
        description=(
            "Country intelligence card: key figures, funding gaps and displacement, built from "
            "live humanitarian sources (HDX, World Bank, GDACS) with a TTL cache. Use it for "
            "a quick country orientation before deeper evidence search. Cached responses are "
            "flagged with cache_hit."
        )
    )
    def get_country_brief(country: str) -> str:
        """Args:
        country: ISO3 code, e.g. "SDN".
        """
        result = brief_mod.country_brief(country)
        if not result.get("ok"):
            return json.dumps({"ok": False, "country": result.get("country"), "error": result.get("error")})
        return _envelope(
            [result["brief"]],
            extra={"country_iso3": result["country"], "cache_hit": result.get("cache_hit", False)},
        )

    # ── corpus status (handy for troubleshooting / onboarding) ─────────────
    @app.tool(
        description=(
            "Report what Sightline's index currently contains: corpus size, publishers, "
            "indicator availability and search-index health. Use it when a query returns "
            "nothing, or when the user asks what data Sightline has."
        )
    )
    def get_index_status() -> str:
        try:
            conn = corpus.connect(readonly=True)
            try:
                status = corpus.index_status(conn)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            status = {"available": False, "chunks": 0, "indexed": 0}
        from datasources import corpus_stats

        # Use this service's configured corpus path (the read-only mount), not
        # the product default, so the report is about the data we actually serve.
        stats = corpus_stats(settings.corpus_db_path)
        return json.dumps(
            {
                "ok": True,
                "corpus": {
                    "reports": stats.get("total_reports", 0),
                    "publishers": stats.get("publishers_total", 0),
                    "latest_date": stats.get("latest_date", ""),
                    "top_publishers": stats.get("top_publishers", [])[:5],
                },
                "search_index": status,
                "indicators": indicators.available(),
            }
        )
