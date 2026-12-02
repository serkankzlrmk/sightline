"""
mcp_server.tools.index — Group A: index tools (no upstream cost).

Spec §5 Group A. These are the tools that make Sightline useful inside someone
else's assistant: cited evidence search, report metadata, country briefs and
tier-labelled numbers. Every response is wrapped in the untrusted-data envelope
and size-capped with a cursor (see sightline_read/response.py).

Every call is quota-checked and audited (T5): the caller's uid comes from the
ASGI scope that BearerAuth populated, never from tool arguments.
"""

from __future__ import annotations

import json
import time
from typing import Literal

from mcp.server.fastmcp import Context

from mcp_server import audit, quota
from mcp_server.identity import context_identity as resolve_identity
from mcp_server.settings import Settings
from sightline_read import briefs as brief_mod
from sightline_read import corpus, indicators, reports, response

TierName = Literal["tier_1_core", "tier_2_context", "tier_3_telemetry"]


def register(app, settings: Settings) -> None:
    max_chars = settings.max_response_chars
    max_snippet = settings.max_snippet_chars

    def _envelope(items: list[dict], **kw) -> str:
        return response.as_text(response.envelope(items, max_chars=max_chars, extra=kw.pop("extra", None), **kw))

    def _guarded(tool: str, group: str, ctx: Context | None, args: dict, fn, count=None) -> str:
        """Quota gate + audit around a tool body."""
        uid, client, tier, _byok = resolve_identity(ctx, settings)
        decision = quota.check_and_consume(uid, group, tier=tier)
        if not decision.allowed:
            audit.log_event(
                uid=uid,
                tool=tool,
                client=client,
                args=args,
                quota_group=group,
                status=decision.reason or "denied",
            )
            return json.dumps(
                {"ok": False, "error": decision.message, "quota": decision.as_dict()},
                ensure_ascii=False,
            )
        started = time.perf_counter()
        try:
            out = fn()
        except Exception as exc:  # noqa: BLE001 — audit then re-raise for the client
            audit.log_event(
                uid=uid,
                tool=tool,
                client=client,
                args=args,
                latency_ms=int((time.perf_counter() - started) * 1000),
                quota_group=group,
                status="error",
                error=str(exc),
            )
            raise
        audit.log_event(
            uid=uid,
            tool=tool,
            client=client,
            args=args,
            latency_ms=int((time.perf_counter() - started) * 1000),
            result_count=count(out) if count else 0,
            quota_group=group,
            status="ok",
        )
        return out

    def _count_items(out: str) -> int:
        try:
            data = json.loads(out)
            return int(len(data.get("data") or []))
        except (ValueError, TypeError):
            return 0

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
        ctx: Context,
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
        args = {
            "query": query,
            "countries": countries,
            "sources": sources,
            "date_from": date_from,
            "date_to": date_to,
            "limit": limit,
        }
        if len(query or "") > 300:
            return json.dumps(
                {
                    "ok": False,
                    "error": "query is too long (max 300 characters) — shorten it and retry",
                }
            )
        for name, value in (("countries", countries), ("sources", sources)):
            if len(value or "") > 300:
                return json.dumps({"ok": False, "error": f"{name} is too long (max 300 characters)"})

        def run() -> str:
            result = corpus.search(
                (query or "")[:300],
                filters=corpus.SearchFilters(
                    countries=[c.strip() for c in (countries or "").split(",") if c.strip()],
                    sources=[s.strip() for s in (sources or "").split(",") if s.strip()],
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

        return _guarded("search_evidence", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── list_reports / get_report ──────────────────────────────────────────
    @app.tool(
        description=(
            "List reports in the Sightline corpus (newest first) with publisher, date, "
            "countries and URLs. Use it when the user asks 'what has been published about X' "
            "or before fetching a specific report. Returns metadata only, not full text."
        )
    )
    def list_reports(
        ctx: Context,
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
        args = {
            "countries": country,
            "sources": publisher,
            "date_from": date_from,
            "date_to": date_to,
            "limit": limit,
            "cursor": cursor,
        }

        def run() -> str:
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

        return _guarded("list_reports", quota.GROUP_INDEX, ctx, args, run, _count_items)

    @app.tool(
        description=(
            "Fetch one report's metadata (title, publisher, date, countries, themes, URL) by "
            "report_id from a previous list_reports or search_evidence result. Use the URL to "
            "cite the source. Full text is not returned."
        )
    )
    def get_report(ctx: Context, report_id: int) -> str:
        """Args:
        report_id: numeric id from search_evidence or list_reports.
        """
        args = {"report_id": report_id}

        def run() -> str:
            item = reports.get_report(report_id)
            if not item:
                return json.dumps({"ok": False, "error": f"report {report_id} not found in the corpus"})
            return _envelope([item])

        return _guarded("get_report", quota.GROUP_INDEX, ctx, args, run, _count_items)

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
        ctx: Context,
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
        args = {"country_iso3": country_iso3, "indicator": indicators_filter, "tier": tier}

        def run() -> str:
            wanted = tuple(i.strip() for i in (indicators_filter or "").split(",") if i.strip())
            result = indicators.series(
                indicators.SeriesQuery(
                    country_iso3=(country_iso3 or "").strip().upper(),
                    indicators=wanted,
                    tier=tier or "",
                )
            )
            extra = {
                "country_iso3": (country_iso3 or "").strip().upper(),
                "tiers": result["tiers"],
                "mixed_tiers": result["mixed_tiers"],
                "tier_note": result["tier_note"],
            }
            if not result["points"]:
                extra["empty_reason"] = (
                    "No stored indicator rows for this country yet. The store is filled by the "
                    "daily ingest (OCHA FTS funding, IOM DTM displacement); use search_evidence "
                    "for narrative evidence in the meantime."
                )
            return _envelope(result["points"], extra=extra)

        return _guarded("get_funding_and_displacement", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── SITREP artifacts ───────────────────────────────────────────────────
    @app.tool(
        description=(
            "List situation reports (SITREPs) generated for a country. Use it when the user "
            "wants an existing structured analysis rather than fresh evidence search."
        )
    )
    def list_sitreps(ctx: Context, country: str = "", limit: int = 10) -> str:
        """Args:
        country: optional country name filter.
        limit: 1-25 (default 10).
        """
        args = {"countries": country, "limit": limit}

        def run() -> str:
            result = reports.list_sitreps(country=country, limit=limit)
            return _envelope(result["items"], total=result.get("total"))

        return _guarded("list_sitreps", quota.GROUP_INDEX, ctx, args, run, _count_items)

    @app.tool(
        description=(
            "Fetch a generated SITREP by id (from list_sitreps) with its sections and "
            "citations. Use it to quote or summarise an existing analysis."
        )
    )
    def get_sitrep(ctx: Context, sitrep_id: str) -> str:
        """Args:
        sitrep_id: id from list_sitreps.
        """
        args = {"sitrep_id": sitrep_id}

        def run() -> str:
            item = reports.get_sitrep(sitrep_id)
            if not item:
                return json.dumps({"ok": False, "error": f"sitrep {sitrep_id!r} not found"})
            return _envelope([item])

        return _guarded("get_sitrep", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── country brief ──────────────────────────────────────────────────────
    @app.tool(
        description=(
            "Country intelligence card: key figures, funding gaps and displacement, built from "
            "live humanitarian sources (HDX, World Bank, GDACS) with a TTL cache. Use it for "
            "a quick country orientation before deeper evidence search. Cached responses are "
            "flagged with cache_hit."
        )
    )
    def get_country_brief(ctx: Context, country: str) -> str:
        """Args:
        country: ISO3 code, e.g. "SDN".
        """
        args = {"country_iso3": country}

        def run() -> str:
            result = brief_mod.country_brief(country)
            if not result.get("ok"):
                return json.dumps({"ok": False, "country": result.get("country"), "error": result.get("error")})
            return _envelope(
                [result["brief"]],
                extra={
                    "country_iso3": result["country"],
                    "cache_hit": result.get("cache_hit", False),
                },
            )

        return _guarded("get_country_brief", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── corpus status (troubleshooting / onboarding) ───────────────────────
    @app.tool(
        description=(
            "Report what Sightline's index currently contains: corpus size, publishers, "
            "indicator availability and search-index health. Use it when a query returns "
            "nothing, or when the user asks what data Sightline has."
        )
    )
    def get_index_status(ctx: Context) -> str:
        def run() -> str:
            try:
                conn = corpus.connect(readonly=True)
                try:
                    status = corpus.index_status(conn)
                finally:
                    conn.close()
            except Exception:  # noqa: BLE001
                status = {"available": False, "chunks": 0, "indexed": 0}
            from datasources import corpus_stats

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
                },
                ensure_ascii=False,
            )

        return _guarded("get_index_status", quota.GROUP_INDEX, ctx, {}, run)
