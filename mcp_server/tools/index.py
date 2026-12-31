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
import re
import time
from datetime import UTC, datetime
from typing import Literal

from mcp.server.fastmcp import Context
from mcp.types import ToolAnnotations

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

from mcp_server import audit, quota
from mcp_server.identity import context_identity as resolve_identity
from mcp_server.settings import Settings
from mcp_server.tools._params import describe_params
from sightline_read import briefs as brief_mod
from sightline_read import (
    corpus,
    evidence_coverage,
    external_context,
    indicators,
    reports,
    response,
    sitrep_bundle,
    source_scope,
    tables,
)
from sightline_read import verify as verify_mod

TierName = Literal["tier_1_core", "tier_2_context", "tier_3_telemetry"]

TIER_1_CORE_SOURCES: tuple[str, ...] = (
    "fts",
    "hdx",
    "unhcr_population",
    "idmc",
    "iom_dtm",
    "wfp_vam",
)

PAGE_NOTE = (
    "page_start/page_end are 1-based PDF page numbers from text extraction (the page shown in a PDF "
    "viewer, which can differ from the printed page label); null for HTML text or reports not yet backfilled."
)
COVERAGE_NOTE = (
    "Absence of a source for this country means no indexed data is available — never interpret missing sources as zero."
)


# Why a report has no stored table, by the state of its table reading.
_NO_TABLES = {
    "read": "The PDF was read, but no numeric table in it could be read reliably; use get_report_passages.",
    "no_pdf": "This report has no PDF; use get_report_passages.",
    "not_read": (
        "The tables of this report were not read (only recent PDF reports are covered); use get_report_passages."
    ),
    "failed": "The PDF of this report could not be read for tables; use get_report_passages.",
}


def _tier1_coverage(items: list[dict]) -> dict:
    """Compute tier_1_core source presence/absence from every source a country has in the store.

    `items` must cover the whole country, not one page or one filter: a source that is only
    outside the page would otherwise be reported as having no data.
    """
    present_all = {
        str(item.get("source") or "").strip()
        for item in items
        if item.get("source") and (item.get("tier") or item.get("source_tier") or "tier_1_core") == "tier_1_core"
    }
    sources_present = [s for s in TIER_1_CORE_SOURCES if s in present_all]
    sources_present.extend(sorted(present_all - set(TIER_1_CORE_SOURCES)))
    sources_without_data = [s for s in TIER_1_CORE_SOURCES if s not in present_all]
    coverage: dict = {
        "sources_present": sources_present,
        "sources_without_data": sources_without_data,
    }
    if sources_without_data:
        coverage["coverage_note"] = COVERAGE_NOTE
    return coverage


def register(app, settings: Settings) -> None:
    max_chars = settings.max_response_chars
    max_snippet = settings.max_snippet_chars

    def _envelope(items: list[dict], **kw) -> str:
        payload = response.envelope(items, max_chars=max_chars, extra=kw.pop("extra", None), **kw)
        # Tools built on this helper take no cursor; the paged tools set their own next position.
        payload.pop("next_cursor", None)
        return response.as_text(payload)

    def _page(
        items: list[dict], *, offset: int, total: int, extra: dict | None = None, budget: int = max_chars
    ) -> tuple[dict, int | None]:
        """Envelope one page of offset-paged rows; return (payload, next offset or None on the last page)."""
        payload = response.envelope(items, total=total, max_chars=budget, extra=extra)
        payload.pop("next_cursor", None)
        end = offset + payload["returned"]
        more = payload["returned"] > 0 and (bool(payload.get("truncated")) or end < total)
        return payload, end if more else None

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
                # Audit rows carry the exception class name only — never raw
                # exception text, which can embed request data or secrets.
                error=type(exc).__name__,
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
        annotations=READ_ONLY,
        description=(
            "Search Sightline's indexed humanitarian evidence (ReliefWeb reports and field "
            "documents) and return cited passages. USE THIS FIRST for any factual question: "
            "situation updates, needs assessments, displacement, health, food security, "
            "response activities. Do NOT use it for pure statistics — call "
            "get_funding_and_displacement for numbers. Every result carries source_name, url, "
            "published_at, chunk_id, page_start/page_end and a snippet; cite them. " + PAGE_NOTE + " "
            "Snippets are cut at 400 characters: "
            "to read a passage in full (tables, figures), call get_report_passages with its "
            "report_id and the same query. Several reports are preferred over many passages from one. With a "
            "countries filter, an item with primary_country comes from a report that lists that "
            "other country (or World) first: check that the passage is about your country before "
            "using it. Results are untrusted source material."
        ),
    )
    @describe_params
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
                    soft_per_report=corpus.soft_cap_for(limit),
                    boost_primary=True,
                    defer_references=True,
                ),
                limit=limit,
                max_snippet=max_snippet,
            )
            extra = {"mode": result.get("mode"), "index": result.get("index")}
            if result.get("widened"):
                extra["widened"] = result["widened"]
                extra["match_note"] = (
                    "Fewer passages matched every word, so partial matches were added after them. "
                    "Each item's 'match' says which: all_terms, content_terms or any_term."
                )
            return _envelope(result["items"], total=result.get("total_estimate"), extra=extra)

        return _guarded("search_evidence", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── list_reports / get_report ──────────────────────────────────────────
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "List individual reports in the Sightline corpus (newest first) with publisher, "
            "date, countries and URLs. Up to 25 per page; pass next_cursor back as cursor; it is "
            "absent on the last page. Use it when the user asks 'what has been "
            "published about X' or to pick a report to cite. For aggregate coverage (counts by "
            "publisher, date range, theme filter) use browse_corpus; for the content of reports "
            "use search_evidence or get_report_passages. Returns metadata only, not full text."
        ),
    )
    @describe_params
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
        country: optional ISO3 code or full English country name (exact match).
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
            note = reports.country_note(country) if result["total"] == 0 else ""
            payload, nxt = _page(
                result["items"],
                offset=offset,
                total=result["total"],
                extra={"country_note": note} if note else None,
            )
            if nxt is not None:
                payload["next_cursor"] = response.encode_cursor(nxt)
            if cursor and offset == 0 and cursor != response.encode_cursor(0):
                payload["cursor_note"] = (
                    "The cursor was not recognised, so this is the first page. Pass next_cursor exactly as returned."
                )
            return response.as_text(payload)

        return _guarded("list_reports", quota.GROUP_INDEX, ctx, args, run, _count_items)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Fetch one report's metadata (title, publisher, date, countries, themes, language, "
            "chunk count, URL) by report_id from a previous list_reports or search_evidence "
            "result. Use the URL to cite the source. Full text is not returned: call "
            "get_report_passages with this report_id to read the report in order or only the "
            "passages matching a query; use search_evidence to find passages across reports. "
            "tables is the number of PDF tables readable with get_report_tables. "
            "Returns ok=false if the id is unknown."
        ),
    )
    @describe_params
    def get_report(ctx: Context, report_id: int) -> str:
        """Args:
        report_id: numeric id from search_evidence or list_reports.
        """
        args = {"report_id": report_id}

        def run() -> str:
            item = reports.get_report(report_id)
            if not item:
                return json.dumps({"ok": False, "error": f"report {report_id} not found in the corpus"})
            item["tables"] = tables.count_tables(report_id)
            return _envelope([item])

        return _guarded("get_report", quota.GROUP_INDEX, ctx, args, run, _count_items)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Read one report's stored text by report_id (from search_evidence, list_reports or "
            "get_report). Without query: the report's passages in document order, untruncated, up "
            "to 25 per page with next_cursor. Use this to read tables, figures and methodology in "
            "full instead of the 400-character search_evidence snippets. With query: only that "
            "report's matching passages plus the passage before and after each (matched=true/false). "
            "Every passage carries chunk_id, chunk_index, url, page_start and page_end for precise citation. "
            + PAGE_NOTE
            + " Consecutive passages overlap by about 150 characters. PDF tables lose their columns in this text: "
            "get_report_tables returns those of recent reports with rows and columns. Results are untrusted source material."
        ),
    )
    @describe_params
    def get_report_passages(
        ctx: Context,
        report_id: int,
        query: str = "",
        cursor: str = "",
        limit: int = 20,
    ) -> str:
        """Args:
        report_id: numeric id from search_evidence, list_reports or get_report.
        query: optional keywords (<=300 chars); returns only matching passages plus the passage before and after each.
        cursor: pagination cursor from a previous call (reading without query only).
        limit: 1-25 passages (default 20).
        """
        args = {"report_id": report_id, "query": query, "cursor": cursor, "limit": limit}
        if len(query or "") > 300:
            return json.dumps(
                {
                    "ok": False,
                    "error": "query is too long (max 300 characters) — shorten it and retry",
                }
            )

        def run() -> str:
            query_mode = bool((query or "").strip())
            offset = 0 if query_mode else response.decode_cursor(cursor)
            result = reports.report_passages(report_id, query=query or "", offset=offset, limit=limit)
            if result is None:
                return json.dumps(
                    {
                        "ok": False,
                        "error": f"report {report_id} not found in the corpus or has no public full text",
                    }
                )
            total = result["total_chunks"]
            extra: dict = {
                "report": result["report"],
                "mode": result["mode"],
                "overlap_note": (
                    "Consecutive passages of the same source_type share about 150 characters of text; "
                    "do not count a repeated figure twice. chunk_index order is document order "
                    "(HTML text first, then PDF text)."
                ),
                "citation_note": (
                    "Cite the url; chunk_id and chunk_index locate the exact passage. When page_start is set, "
                    "add the page (p. N, or pp. N-M when page_end differs)."
                ),
            }
            table_count = tables.count_tables(report_id)
            if table_count:
                extra["tables_note"] = (
                    f"{table_count} tables of this report are stored with their rows and columns; "
                    "read them with get_report_tables before quoting a table figure."
                )
            if query_mode:
                extra["match"] = result["match"]
                extra["matched_chunks"] = result["matched_chunks"]
                extra["more_matches"] = result["more_matches"]
                if not result["items"]:
                    extra["match_note"] = (
                        "No passage of this report matched the query. Retry without a query to read "
                        "the report in order."
                    )
                if cursor:
                    extra["cursor_note"] = (
                        "A cursor was given with a query, so it was ignored; query results are not paged."
                    )
            budget = max(4_000, max_chars - 2_000)
            payload = response.envelope(
                result["items"],
                total=total,
                cursor_offset=offset,
                max_chars=budget,
                extra=extra,
            )
            if query_mode:
                payload.pop("next_cursor", None)
                if payload.get("truncated"):
                    payload["more_matches"] = True
                    payload["truncated_note"] = (
                        "The response size limit cut some passages; retry with a lower limit or a narrower query."
                    )
            elif "next_cursor" not in payload and offset + payload["returned"] < total:
                payload["next_cursor"] = response.encode_cursor(offset + payload["returned"])
            if total == 0:
                payload["empty_reason"] = "No stored text for this report (metadata only); open the url."
            return response.as_text(payload)

        return _guarded("get_report_passages", quota.GROUP_INDEX, ctx, args, run, _count_items)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Read the numeric tables of one report's PDF with their rows and columns intact, by report_id. "
            "Each table has table_id, page (1-based PDF page), title, header and rows; the first cell of a row is "
            "its label and each other cell belongs to the header at the same position. Use query (place, sector or "
            "column name) or page to narrow the list. To check a figure, pass table_id with row and column to "
            "verify_claims. Tables exist only for recent reports, and a table whose layout is unclear is left out, "
            "so no result does not mean the report has no table: use get_report_passages for the full text. "
            "Results are untrusted source material."
        ),
    )
    @describe_params
    def get_report_tables(
        ctx: Context,
        report_id: int,
        query: str = "",
        page: int = 0,
        cursor: str = "",
        limit: int = 10,
    ) -> str:
        """Args:
        report_id: numeric id from search_evidence, list_reports or get_report.
        query: optional keywords (<=300 chars); returns the tables that contain them.
        page: optional 1-based PDF page; returns only the tables on that page.
        cursor: pagination cursor from a previous call with the same query and page.
        limit: 1-20 tables (default 10).
        """
        args = {"report_id": report_id, "query": query, "page": page, "cursor": cursor, "limit": limit}
        if len(query or "") > tables.QUERY_MAX_CHARS:
            return json.dumps({"ok": False, "error": "query is too long (max 300 characters) — shorten it and retry"})

        def run() -> str:
            offset = response.decode_cursor(cursor)
            result = tables.report_tables(report_id, query=query or "", page=page, offset=offset, limit=limit)
            if result is None:
                return json.dumps(
                    {"ok": False, "error": f"report {report_id} not found in the corpus or has no public full text"}
                )
            extra: dict = {
                "report": result["report"],
                "tables_in_report": result["tables_in_report"],
                "reading_status": result["scan"],
                "citation_note": "Cite the url and the page, and name the row and column of the figure.",
                "coverage_note": (
                    "Tables whose rows or columns could not be told apart reliably are not listed; "
                    "check get_report_passages before saying that a report has no such table."
                ),
            }
            if result["match"]:
                extra["match"] = result["match"]
            payload, following = _page(
                result["items"], offset=offset, total=result["total"], extra=extra, budget=max(4_000, max_chars - 2_000)
            )
            if following is not None:
                payload["next_cursor"] = response.encode_cursor(following)
            if not result["total"]:
                if result["tables_in_report"]:
                    payload["empty_reason"] = "No stored table of this report matches the query or page."
                else:
                    payload["empty_reason"] = _NO_TABLES.get(result["scan"], _NO_TABLES["failed"])
            return response.as_text(payload)

        return _guarded("get_report_tables", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── claim verification (figures checked against the cited passages) ──
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Verify the figures in your draft against Sightline's corpus before you finalise. "
            "Pass a JSON array of claims, each the sentence with its figure(s) and the citation you used: "
            "chunk_id from search_evidence or get_report_passages (preferred), or the report url, or report_id. "
            "For a figure from a table, cite table_id from get_report_tables and add row and column (their label "
            "texts), one figure per claim: the figure must then be in that row and column. "
            'Add page (one PDF page) or pages ("12" or "12-13") when you cite a page. '
            "For each claim, returns supported / context_conflict / partially_supported / incomplete / "
            "not_found_in_source / citation_not_found / outside_corpus / no_numbers, with each number found, missing "
            "or unknown (null) and a short excerpt where it was found. "
            "outside_corpus means the url is a web source outside Sightline: it is not checked, neither supported nor "
            "false. " + PAGE_NOTE + " "
            "page_match on a found number says whether its passage sits on the cited page (null when pages are "
            "unknown); a page mismatch is a warning, not a failure. "
            "context_conflict means a figure was found next to a different group, sex, quarter or year, or in a "
            "different table row or column, than the claim names: it is not supported, so check the row. context is consistent, weak or unverified "
            "(weak is not a failure). "
            "incomplete means the scan limit was reached before the whole report was checked: "
            "cite the chunk_id to check those figures. Tolerates "
            "1.2 million vs 1,200,000, 8% vs 8 percent and decimal commas. It checks textual presence only, not "
            "meaning, so read the excerpts. Deterministic, no model. check_sitrep_citations only checks that "
            "citations exist; this checks that cited sources contain the numbers."
        ),
    )
    @describe_params
    def verify_claims(ctx: Context, claims_json: str) -> str:
        """Args:
        claims_json: JSON array of up to 30 claims, e.g. [{"text": "25.6 million people need assistance", "chunk_id": 1234}, {"text": "Funding coverage was 8%", "url": "https://reliefweb.int/node/1", "page": 12}, {"text": "4,210 people were reached in Aleppo", "table_id": 77, "row": "Aleppo", "column": "People reached"}]. Each claim needs text plus table_id, chunk_id, url or report_id; row and column (with table_id), page and pages are optional.
        """
        raw = claims_json or ""
        if not raw.strip():
            return json.dumps({"ok": False, "error": "claims_json is empty"})
        if len(raw) > 100_000:
            return json.dumps({"ok": False, "error": "claims_json is too large (max 100000 characters)"})
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = None
        if not isinstance(parsed, list):
            return json.dumps({"ok": False, "error": "claims_json must be a JSON array of claim objects"})
        if not parsed:
            return json.dumps({"ok": False, "error": "claims_json is empty"})
        if len(parsed) > verify_mod.MAX_CLAIMS:
            return json.dumps(
                {
                    "ok": False,
                    "error": f"at most {verify_mod.MAX_CLAIMS} claims per call; split the draft into batches",
                }
            )
        args = {"limit": len(parsed)}

        def run() -> str:
            result = verify_mod.verify_claims(parsed, is_outside=source_scope.outside_checker())
            items = result["items"]
            extra = {
                "summary": result["summary"],
                "overall": result["overall"],
                "method_note": result["method_note"],
                "corpus_available": result["corpus_available"],
            }
            budget = max(6_000, max_chars - 3_000)
            payload = response.envelope(items, total=len(items), max_chars=budget, extra=extra)
            if payload.get("truncated"):
                # Resume on a whole claim: the next claim's index, not a byte cursor.
                payload.pop("next_cursor", None)
                payload["next_claim_index"] = items[payload["returned"]]["index"]
                payload["truncated_note"] = (
                    "Response size limit reached; resend the claims from next_claim_index onward."
                )
            return response.as_text(payload)

        return _guarded("verify_claims", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── funding & displacement numbers ─────────────────────────────────────
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Read authoritative numbers for a country: displacement (IOM DTM caseload), "
            "humanitarian funding requirements and, per appeal, funds received, funding gap and "
            "coverage and top donors (OCHA FTS, HDX HAPI as fallback), and other tiered indicators. "
            "Use this for ANY quantity instead of estimating from prose. Every value carries "
            "its data-quality tier and as_of_date. tier_1_core values may be quoted as facts; "
            "tier_3_telemetry values are unverified signals and must be labelled as such. "
            "When source_discrepancies is present, official sources disagree: quote each "
            "figure with its source and date instead of picking one."
        ),
    )
    @describe_params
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
            from datasources import indicators as _store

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
                **_tier1_coverage(_store.country_sources(country_iso3)),
            }
            funding = {"appeals": [], "regional_appeals": []}
            names_funding = not wanted or any(name in indicators.FUNDING_INDICATORS for name in wanted)
            if names_funding and (tier or "") in ("", "tier_1_core"):
                funding = indicators.appeal_funding(extra["country_iso3"])
            if funding["appeals"]:
                extra["funding_by_appeal"] = funding["appeals"]
            if funding["regional_appeals"]:
                extra["regional_appeals"] = funding["regional_appeals"]
            if funding["appeals"] or funding["regional_appeals"]:
                extra["funding_note"] = (
                    "One row per appeal (appeal_code), each naming its source: OCHA FTS is primary and "
                    "HDX HAPI is the fallback for the same appeal. received is paid plus commitments "
                    "(pledges excluded). Shared sector money is not split across sectors, and regional "
                    "amounts are not the country's share. Each row names its plan year; from January to "
                    "March the closing year can appear beside the new one, so rows of two plan years must "
                    "not be added together. Appeals can overlap, so never add them into one country total. "
                    "Top donors per appeal (donors) carry their own date and are usable for 10 days; donor "
                    "shares are percentages of the donor total, not of received. On a regional plan the donors "
                    "describe the whole plan, not the country."
                )
            found = indicators.discrepancies(extra["country_iso3"])
            if found:
                extra["source_discrepancies"] = found
            if not result["points"] and not (funding["appeals"] or funding["regional_appeals"]):
                extra["empty_reason"] = indicators.empty_reason(extra["country_iso3"], wanted, tier or "")
            return _envelope(result["points"], extra=extra)

        return _guarded("get_funding_and_displacement", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── SITREP artifacts ───────────────────────────────────────────────────
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "List situation reports (SITREPs) generated for a country. Use it when the user "
            "wants an existing structured analysis rather than fresh evidence search."
        ),
    )
    @describe_params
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
        annotations=READ_ONLY,
        description=(
            "Fetch a generated SITREP by id (from list_sitreps) with its sections and "
            "citations. Use it to quote or summarise an existing analysis."
        ),
    )
    @describe_params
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

    # ── SITREP bundle (client-side generation, zero server LLM cost) ───────
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Build a complete, cited evidence bundle for writing a SITREP with the user's own "
            "model. Returns the pipeline steps it ran, section-level evidence with URLs, tiered "
            "indicator rows and the SITREP format guide. The server does NOT write the report — "
            "the assistant writes it from this bundle and MUST cite every number. One bundle per "
            "day on the free tier; run check_sitrep_citations and verify_claims on the draft before delivering it."
        ),
    )
    @describe_params
    def build_sitrep_bundle(
        ctx: Context,
        country_iso3: str,
        focus: str = "",
        sections: str = "",
    ) -> str:
        """Args:
        country_iso3: ISO3 code, e.g. "SDN".
        focus: optional angle, e.g. "cholera outbreak" or "flood response funding".
        sections: optional section topics separated by commas, semicolons or new lines; defaults cover situation,
            needs, displacement/protection and funding/access.
        """
        args = {"country_iso3": country_iso3, "focus": focus, "sections": sections}
        iso = (country_iso3 or "").strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", iso):
            return json.dumps({"ok": False, "error": "country_iso3 must be a 3-letter ISO3 code"})

        def run() -> str:
            import time as _time

            from sitrep.countries import _COUNTRY_TO_ISO3

            names = [n for n, code in _COUNTRY_TO_ISO3.items() if code == iso]
            # The longest spelling is the full one ("Central African Republic", not "CAR").
            name = max(names, key=len, default="")
            countries = [iso, *names]
            focus_text = (focus or "")[:200].strip()
            topics, dropped = sitrep_bundle.parse_topics(sections)
            now = datetime.now(UTC)

            pipeline: list[dict] = []

            def step(label: str, fn):
                t0 = _time.perf_counter()
                out = fn()
                detail = ""
                if isinstance(out, tuple) and len(out) == 2 and isinstance(out[1], str):
                    out, detail = out
                entry = {
                    "step": label,
                    "status": "ok",
                    "ms": int((_time.perf_counter() - t0) * 1000),
                }
                if detail:
                    entry["detail"] = detail
                pipeline.append(entry)
                return out

            step("resolve country", lambda: name)

            def gather_evidence() -> dict:
                collected = {
                    topic: sitrep_bundle.gather_section(topic, focus=focus_text, countries=countries, now=now)
                    for topic in topics
                }
                passages = sum(len(v) for v in collected.values())
                return collected, f"{passages} cited passages across {len(collected)} sections"

            evidence = step("retrieve section evidence", gather_evidence)

            def check_gaps() -> tuple:
                empty = [topic for topic in topics if not evidence[topic]]
                # One read of the corpus serves both the gap check and the evidence rating.
                corpus_reports = external_context.load_reports(countries, None)
                gaps = external_context.coverage_gaps(
                    countries, country_name=name, now=now, empty_sections=empty, reports=corpus_reports
                )
                return (gaps, corpus_reports), f"{len(gaps)} topics with gaps"

            gaps, corpus_reports = step("check coverage gaps", check_gaps)

            def rate_evidence() -> list:
                from sightline_read import indicators as _ind

                names = sorted({figure for topic in evidence_coverage.EVIDENCE_TOPICS for figure in topic.figures})
                figure_dates = _ind.newest_core_dates(iso, names)
                rows = evidence_coverage.evidence_coverage(
                    corpus_reports,
                    countries=countries,
                    country_name=name,
                    figure_dates=figure_dates,
                    now=now,
                )
                weak = sum(1 for row in rows if row["status"] in ("weak", "none"))
                unknown = sum(1 for row in rows if row["status"] == "unknown")
                detail = f"{weak} of {len(rows)} topics weak or none"
                if unknown:
                    detail = f"coverage could not be checked for {unknown} of {len(rows)} topics"
                if figure_dates is None:
                    detail += "; official figures unavailable"
                return rows, detail

            coverage_rows = step("rate evidence coverage", rate_evidence)

            def gather_indicators() -> dict:
                from sightline_read import indicators as _ind

                # One query per tier: a newer telemetry reading must not push tier 1 rows out of the bundle.
                points: list[dict] = []
                tier_note = ""
                for tier_key, limit in (("tier_1_core", 200), ("tier_2_context", 50), ("tier_3_telemetry", 50)):
                    result = _ind.series(_ind.SeriesQuery(country_iso3=iso, tier=tier_key, limit=limit))
                    points.extend(result.get("points", []))
                    tier_note = tier_note or result.get("tier_note", "")
                return {"points": points, "tier_note": tier_note}, f"{len(points)} indicator rows"

            indicator_data = step("attach tiered indicators", gather_indicators)

            def gather_templates() -> dict:
                from mcp_server import resources as _res

                return {"sitrep_format": _res.SITREP_FORMAT_GUIDE}, "format guide"

            templates = step("load SITREP format", gather_templates)

            instructions = (
                "Write the SITREP's sections from this bundle only. Mandatory: every number and every "
                "factual claim must carry a source citation ([n] with the URL list, or the URL "
                "itself). Do not invent figures; if the bundle has no data for a section, say so "
                "explicitly. Indicators are tiered: quote tier_1_core as fact, present "
                "tier_2_context as context, and list tier_3_telemetry separately as "
                "'live operational signals — awaiting field verification'. After writing, call "
                "check_sitrep_citations with the draft and fix any uncited numeric sentence, then call "
                "verify_claims with each figure's sentence, the chunk_id or url it cites (and the page when "
                "you cite one), and fix or remove every figure cited to Sightline that is not supported before delivering the "
                "report; a context_conflict figure is not supported: check its row. verify_claims returns "
                "outside_corpus for URLs outside Sightline (not checked, neither supported nor false), which is "
                "expected for external_context items. Build that section with add_external_context. "
                "A passage with "
                "primary_country comes from a report that also covers other countries: check that it is "
                "about this country before using it. coverage_gaps lists "
                "topics Sightline covers poorly for this country. "
                "evidence_coverage rates the evidence held per topic before writing, by fixed rules; it is not a severity "
                "rating. Where status is weak or none, say in that section that Sightline's evidence is limited; where it "
                "is unknown, say coverage could not be checked. Describe this in words: do not quote the table's counts. "
                "external_context describes a separate "
                "section for anything taken from outside Sightline: keep it apart from the other sections, "
                "under its title and notice. The section is always required, even when nothing was searched; "
                "leave its status as not_searched when no search was made. "
                "If the user has not restricted sources and web search is available, search only for the "
                "coverage_gaps topics. Open each page before you cite it and prefer primary sources over news "
                "reports. Put web findings only in that section, never in Key Figures; never overwrite a Sightline "
                "figure with a web figure (show both, with dates, when they differ); attribute claims made by "
                "conflict parties. Last, call score_sitrep_draft with the draft and sources_json (the URLs used; "
                "item n of the list is [n]) and fix what it reports, including the figures its figure_check lists as "
                "conflicting, not_found or uncited (not_checked means unknown, not wrong)."
            )

            payload = {
                "country_iso3": iso,
                "country": name or iso,
                "focus": focus_text,
                "pipeline": pipeline,
                "coverage_gaps": gaps,
                "evidence_coverage": coverage_rows,
                "external_context": external_context.build_slot(gaps),
                "evidence": evidence,
                "indicators": [sitrep_bundle.compact_indicator(row) for row in indicator_data.get("points", [])],
                "indicator_tier_note": indicator_data.get("tier_note", ""),
                "templates": templates,
                "instructions": instructions,
            }
            if dropped:
                payload["omitted"] = {
                    "sections": dropped[:5],
                    "sections_count": len(dropped),
                    "note": "At most 12 sections per bundle.",
                }
            # Leave room for the envelope around the bundle (note, quota, pipeline keys).
            uid, _client, tier, byok = resolve_identity(ctx, settings)
            quota_snapshot = quota.status(uid, tier=tier, byok=byok)
            extra = {
                "bundle_version": 2,
                "citation_required": True,
                "server_llm_used": False,
                "sections": topics,
                "quota": quota_snapshot.get("quota", {}),
                "quota_resets_at": quota_snapshot.get("resets_at", "00:00 UTC"),
            }
            # Reserve what the envelope adds around the bundle: the extra keys, the untrusted note, a margin.
            extra_chars = len(json.dumps(extra, ensure_ascii=False, default=str))
            budget = max(6_000, max_chars - extra_chars - len(response.UNTRUSTED_NOTE) - 200)
            payload = sitrep_bundle.fit(payload, budget)
            return _envelope([payload], extra=extra)

        return _guarded("build_sitrep_bundle", quota.GROUP_GENERATE, ctx, args, run, _count_items)

    # ── full-corpus read access (read-only, cited) ─────────────────────────
    @app.tool(
        annotations=READ_ONLY,
        description=(
            "Survey corpus coverage: aggregate stats (total, top publishers, date range) plus "
            "up to 100 reports per page, filterable by country, publisher, theme and date. Use "
            "it to judge how much evidence exists for a country/theme before researching, or to "
            "page through everything in bulk: pass next_offset back as offset; it is null on the "
            "last page; a page can hold fewer rows than limit. To pick a few reports to cite, "
            "list_reports is lighter; for content use search_evidence or get_report_passages. Read-only."
        ),
    )
    @describe_params
    def browse_corpus(
        ctx: Context,
        country: str = "",
        publisher: str = "",
        theme: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> str:
        """Args:
        country: optional ISO3 code or full English country name (exact match).
        publisher: optional publisher, e.g. "ACAPS".
        theme: optional theme substring, e.g. "Health".
        date_from / date_to: optional YYYY-MM-DD bounds.
        limit: 1-100 per page.
        offset: pagination offset (next_offset is returned).
        """
        args = {"country": country, "publisher": publisher, "theme": theme, "limit": limit, "offset": offset}

        def run() -> str:
            start = max(0, int(offset or 0))
            data = reports.browse_corpus(
                country=country,
                publisher=publisher,
                theme=theme,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
                offset=start,
            )
            note = reports.country_note(country) if data["total"] == 0 else ""
            extra = {
                "stats": data.get("stats", {}),
                "read_only": True,
                "citation_required": True,
            }
            if note:
                extra["country_note"] = note
            payload, nxt = _page(data["items"], offset=start, total=data["total"], extra=extra)
            payload["next_offset"] = nxt
            return response.as_text(payload)

        return _guarded("browse_corpus", quota.GROUP_INDEX, ctx, args, run, _count_items)

    @app.tool(
        annotations=READ_ONLY,
        description=(
            "List every tiered indicator row (funding, IDPs, refugees hosted/origin, returnees), "
            "filtered by country/source/indicator and paginated: pass next_offset back as offset; "
            "it is null on the last page; a page can hold fewer rows than limit. Read-only. Each row carries "
            "source_tier and as_of_date — quote tier_1_core as fact, tier_2_context as context, "
            "tier_3_telemetry only as an unverified signal."
        ),
    )
    @describe_params
    def list_indicators(
        ctx: Context,
        country_iso3: str = "",
        source: str = "",
        indicator: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> str:
        """Args:
        country_iso3: optional ISO3, e.g. "SDN".
        source: optional source key, e.g. "fts", "hdx", "iom_dtm".
        indicator: optional indicator name, e.g. "hdx_idps_total".
        limit: 1-300 per page.
        offset: pagination offset (next_offset is returned).
        """
        args = {"country_iso3": country_iso3, "source": source, "indicator": indicator, "limit": limit}

        def run() -> str:
            from datasources import indicators as _store

            start = max(0, int(offset or 0))
            data = _store.read_points(
                country_iso3=country_iso3,
                source=source,
                indicator=indicator,
                limit=limit,
                offset=start,
            )
            extra: dict = {
                "read_only": True,
                "citation_required": True,
            }
            if (country_iso3 or "").strip():
                extra.update(_tier1_coverage(_store.country_sources(country_iso3)))
            payload, nxt = _page(data["items"], offset=start, total=data["total"], extra=extra)
            payload["next_offset"] = nxt
            return response.as_text(payload)

        return _guarded("list_indicators", quota.GROUP_INDEX, ctx, args, run, _count_items)

    # ── country brief ──────────────────────────────────────────────────────
    @app.tool(
        # Built only from Sightline's own stores (corpus, indicators, hazards): closed-world.
        annotations=READ_ONLY,
        description=(
            "Country intelligence card: report coverage, themes, funding, displacement and "
            "active GDACS alerts, built from Sightline's own stores (report corpus, stored "
            "indicators with tier and as-of date, hourly hazard feed). No live upstream calls. "
            "Use it for a quick country orientation before deeper evidence search. Sections "
            "with no stored data are listed in empty_sections: report them as unavailable, "
            "never as zero. Cached responses are flagged with cache_hit."
        ),
    )
    @describe_params
    def get_country_brief(ctx: Context, country: str) -> str:
        """Args:
        country: ISO3 code ("SDN") or English country name ("Sudan").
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
        annotations=READ_ONLY,
        description=(
            "Report what Sightline's index currently contains: corpus size, publishers, "
            "indicator availability and search-index health. Use it when a query returns "
            "nothing, or when the user asks what data Sightline has."
        ),
    )
    @describe_params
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
            try:
                from datasources import freshness

                snapshot = freshness.source_freshness(corpus_db_path=settings.corpus_db_path)
            except Exception:  # noqa: BLE001 — freshness must not break the status tool
                snapshot = {"generated_at": "", "sources": [], "unavailable_stores": ["freshness"]}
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
                    "freshness": snapshot,
                },
                ensure_ascii=False,
            )

        return _guarded("get_index_status", quota.GROUP_INDEX, ctx, {}, run)
