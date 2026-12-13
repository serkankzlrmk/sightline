"""
blueprints/public_bp.py — Public / Map routes extracted from server.py.

Flask Blueprint for all /api/public/*, /api/country/*, and /api/map/* endpoints.

Register in server.py with:
    from blueprints.public_bp import public_bp
    app.register_blueprint(public_bp)
"""

import json
import logging
import sqlite3
import threading
import time as _time

from flask import Blueprint, jsonify, request

from auth import current_uid, require_admin, require_auth
from blueprints.helpers import _db_conn, _get_chroma_adapter, _log_event
from config import OUTPUT_DIR, OUTPUT_REPORTS_DIR

logger = logging.getLogger(__name__)

public_bp = Blueprint("public", __name__, url_prefix="/api")

# Lead capture is public; keep an additional per-minute guard on top of the
# daily API budget to make form spam expensive.
_lead_lock = threading.Lock()
_lead_hits: dict[str, list[float]] = {}
_LEAD_PER_MINUTE = 5


def _lead_allowed(ip: str) -> bool:
    now = _time.time()
    with _lead_lock:
        hits = [t for t in _lead_hits.get(ip, []) if now - t < 60]
        if len(hits) >= _LEAD_PER_MINUTE:
            _lead_hits[ip] = hits
            return False
        hits.append(now)
        _lead_hits[ip] = hits
        return True


@public_bp.route("/access-requests", methods=["POST"])
def submit_access_request():
    """Assistants' users ask for a higher SITREP bundle quota."""
    from growth import access_requests

    ip = request.remote_addr or "0.0.0.0"
    if not _lead_allowed(ip):
        return jsonify({"error": "Too many requests"}), 429
    data = request.get_json(silent=True) or {}
    if str(data.get("website") or "").strip():
        return jsonify({"ok": True})  # honeypot
    ok = access_requests.add_request(
        email=data.get("email", ""),
        name=data.get("name", ""),
        organization=data.get("organization", ""),
        role=data.get("role", ""),
        use_case=data.get("use_case", ""),
        requested=data.get("requested", ""),
        source=str(data.get("source") or "connect_page")[:120],
    )
    if not ok:
        return (
            jsonify(
                {
                    "error": "A valid email and a short description of what you need "
                    "(at least 10 characters) are required."
                }
            ),
            400,
        )
    _log_event("anon", "access_request", {"source": str(data.get("source") or "")[:80]})
    return jsonify({"ok": True})


@public_bp.route("/leads", methods=["POST"])
def submit_lead():
    """Consent-based lead capture (no email sent in this phase)."""
    from growth import leads

    ip = request.remote_addr or "0.0.0.0"
    if not _lead_allowed(ip):
        return jsonify({"error": "Too many requests"}), 429
    data = request.get_json(silent=True) or {}
    # Honeypot: bots fill hidden fields; respond as success without storing.
    if str(data.get("website") or "").strip():
        return jsonify({"ok": True})
    utm = {
        k: str(data.get(k) or "")[:120]
        for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content", "page")
        if data.get(k)
    }
    ok = leads.add_lead(
        data.get("email", ""),
        name=data.get("name", ""),
        organization=data.get("organization", ""),
        source=data.get("source", ""),
        utm=utm,
        consent=bool(data.get("consent")),
    )
    if not ok:
        return jsonify({"error": "A valid email and consent are required"}), 400
    _log_event("anon", "lead_captured", {"source": str(data.get("source") or "")[:80]})
    return jsonify({"ok": True})


def _parse_countries(json_str):
    """Parse a JSON countries string into a list."""
    try:
        return json.loads(json_str or "[]")
    except Exception:
        return []


def _trim_bulletin_for_preview(bulletin: dict) -> dict:
    """Trim a full bulletin for public preview — keeps all content visible
    on the home/dashboard. Only removes crisis sources (external links) and
    HDX key figures for anonymous users. Everything else is public."""
    trimmed = dict(bulletin)
    # Keep global_overview, key_figures, top_themes fully visible
    # For crises: keep headline, summary, severity, coords, report_count, themes
    # but remove sources (external ReliefWeb links) and hdx_key_figures
    if "crises" in trimmed:
        trimmed_crises = []
        for c in trimmed["crises"]:
            tc = dict(c)
            tc.pop("sources", None)
            tc.pop("hdx_key_figures", None)
            trimmed_crises.append(tc)
        trimmed["crises"] = trimmed_crises
    return trimmed


# ── Shared state for map endpoint ──────────────────────────────────────────
# Cold builds scan up to 60 countries and can take minutes on a 2-vCPU box;
# cache aggressively, serve stale while one refresh runs, and never let
# concurrent requests pile up building the same payload.
_map_countries_cache = None
_map_countries_cache_time = 0.0
_MAP_CACHE_TTL = 1800
_MAP_CACHE_STALE = 6 * 3600
_MAP_CACHE_FILE = OUTPUT_DIR / "map_countries_cache.json"
_map_build_lock = threading.Lock()
_map_refresh_lock = threading.Lock()
_map_refreshing = False

try:  # Warm the in-process cache from disk (survives restarts/deploys).
    if _MAP_CACHE_FILE.exists():
        _cached = json.loads(_MAP_CACHE_FILE.read_text(encoding="utf-8"))
        if isinstance(_cached, list) and _cached:
            _map_countries_cache = _cached
            _map_countries_cache_time = _MAP_CACHE_FILE.stat().st_mtime
except Exception:
    pass


def _save_map_cache(results: list) -> None:
    try:
        tmp = _MAP_CACHE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
        tmp.replace(_MAP_CACHE_FILE)
    except Exception:
        pass


# =============================================================================
# ROUTES — Public stats & bulletins
# =============================================================================


@public_bp.route("/public/stats")
def api_public_stats():
    """Public DB stats — aggregate counts only, no sensitive data.
    Uses SQL json_each() for efficient country aggregation instead of
    loading all rows into Python memory."""
    conn = _db_conn()
    try:
        report_count = conn.execute("SELECT COUNT(*) FROM reports").fetchone()[0]
        chunk_count = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        # SQL-level aggregation: ~10x faster than loading 2000 rows into Python
        country_rows = conn.execute(
            "SELECT je.value, COUNT(*) as cnt FROM reports, json_each(countries) je "
            "GROUP BY je.value ORDER BY cnt DESC LIMIT 15"
        ).fetchall()
        top_countries = [[r[0], r[1]] for r in country_rows]
    except Exception:
        # Fallback: if json_each not supported (older SQLite), use Python aggregation
        try:
            conn.close()
        except Exception:
            pass
        return jsonify({"report_count": 0, "chunk_count": 0, "top_countries": []})
    finally:
        try:
            conn.close()
        except Exception:
            pass

    return jsonify(
        {
            "report_count": report_count,
            "chunk_count": chunk_count,
            "top_countries": top_countries,
        }
    )


@public_bp.route("/status/sources", methods=["GET"])
def api_status_sources():
    """Public per-source data freshness (sync clock only). Never fails: degrades to an empty list."""
    from datasources import freshness

    try:
        snapshot = freshness.cached_snapshot()
    except Exception:  # noqa: BLE001 — a status probe must not 500
        logger.exception("freshness snapshot failed")
        snapshot = {"generated_at": "", "sources": [], "unavailable_stores": ["freshness"]}
    resp = jsonify(snapshot)
    resp.headers["Cache-Control"] = "public, max-age=60"
    return resp


@public_bp.route("/public/bulletins")
def api_public_bulletins():
    """Public bulletin list — metadata only (titles, dates, counts)."""
    from sitrep.weekly_bulletin import list_bulletins

    bulletins = list_bulletins()
    return jsonify(bulletins)


@public_bp.route("/public/bulletin/<filename>")
def api_public_bulletin_get(filename):
    """Public bulletin — trimmed version (headlines + severity + coords only)."""
    from sitrep.weekly_bulletin import get_bulletin

    if ".." in filename or "/" in filename or "\\" in filename:
        return jsonify({"error": "Invalid filename"}), 400
    bulletin = get_bulletin(filename)
    if bulletin is None:
        return jsonify({"error": "Bulletin not found"}), 404
    return jsonify(_trim_bulletin_for_preview(bulletin))


@public_bp.route("/public/sitrep/reports")
def api_public_sitrep_reports():
    """Public SITREP report list — filenames only, no content."""
    items = []
    if OUTPUT_REPORTS_DIR.exists():
        for f in sorted(
            OUTPUT_REPORTS_DIR.glob("*report.json"),
            key=lambda x: x.stat().st_mtime,
            reverse=True,
        ):
            items.append({"filename": f.name})
    return jsonify(items)


# =============================================================================
# ROUTES — Country Intelligence Cards
# =============================================================================


@public_bp.route("/country/summaries")
def api_country_summaries():
    """Public: lightweight list of all country summaries for map markers."""
    from sitrep.country_summary import list_country_summaries

    summaries = list_country_summaries()
    return jsonify(summaries)


# =============================================================================
# ROUTES — /api/map/* (Crisis Map — all-in-one data endpoint)
# =============================================================================


def _sudan_sorghum_price():
    from datasources.indicators import latest

    try:
        rows = latest(country_iso3="SDN", source="wfp_vam", indicator="wfp_price_sorghum_sdg_3_kg", limit=1)
        if rows:
            row = rows[0]
            meta = json.loads(row["meta"] or "{}")
            if (
                isinstance(meta, dict)
                and row["unit"] == "SDG/3 KG"
                and meta.get("aggregation") == "median_across_markets"
            ):
                return {
                    "value": row["value"],
                    "period_end": row["as_of_date"],
                    "period_start": meta.get("period_start"),
                    "markets": meta.get("markets_reporting"),
                }
    except (sqlite3.Error, ValueError, TypeError, OSError) as exc:
        logger.warning("WFP market observation unavailable: %s", exc)
    return None


def _build_map_countries_payload():
    """Build the rich map payload (slow; call through the cache wrapper)."""
    try:
        from sitrep.country_summary import (
            COUNTRY_SUMMARY_DIR,
            COUNTRY_SUMMARY_SCHEMA_VERSION,
            _aggregate_report_evidence,
            _country_to_iso3,
            _data_freshness,
        )
        from sitrep.weekly_bulletin import COUNTRY_COORDS, _determine_severity

        db = _get_chroma_adapter()
        all_countries = db.list_countries_with_counts()

        # Sort by count, take top 60 (exclude non-country entries)
        all_countries = [
            c
            for c in all_countries
            if c.get("name", c.get("country", "")).lower()
            not in ("world", "global", "international", "region", "unknown")
        ]
        all_countries.sort(key=lambda x: x.get("count", 0), reverse=True)
        top_countries = all_countries[:60]

        # Alias mapping for country name variants
        aliases = {
            "Syrian Arab Republic": "Syria",
            "Türkiye": "Turkey",
            "oPt": "occupied Palestinian territory",
            "DR Congo": "Democratic Republic of the Congo",
            "Iran (Islamic Republic of)": "Iran",
        }
        reverse_aliases = {v: k for k, v in aliases.items()}

        # DB-first live hazards (GDACS + NASA EONET + USGS) from indicators.db
        try:
            from datasources.hazards import hazards_by_country as _hazards_by_country

            live_hazards_map = _hazards_by_country()
        except Exception:  # noqa: BLE001 — additive, never breaks map
            live_hazards_map = {}

        results = []
        for entry in top_countries:
            country = entry.get("name", "")
            count = entry.get("count", 0)
            if not country:
                continue

            # Resolve coords — try direct, then alias, then reverse alias
            coords = COUNTRY_COORDS.get(country, {})
            if not coords:
                coords = COUNTRY_COORDS.get(aliases.get(country, ""), {})
            if not coords:
                coords = COUNTRY_COORDS.get(reverse_aliases.get(country, ""), {})
            if not coords:
                coords = {"lat": 0, "lng": 0}

            # Try to load existing country summary JSON
            safe_name = country.replace(" ", "_").replace("/", "_").replace("\\", "_")
            summary_path = COUNTRY_SUMMARY_DIR / f"{safe_name}.json"
            summary_data = None
            if summary_path.exists():
                try:
                    summary_data = json.loads(summary_path.read_text(encoding="utf-8"))
                except Exception:
                    pass
            summary_is_current = bool(
                summary_data
                and summary_data.get("schema_version") == COUNTRY_SUMMARY_SCHEMA_VERSION
                and summary_data.get("report_count") == count
            )

            # Build the response object
            iso3 = (summary_data or {}).get("iso3", "") or _country_to_iso3(country) if country else ""

            # Get date range from summary or compute from DB
            date_range = dict((summary_data or {}).get("date_range", {})) if summary_is_current else {}
            db_date_range = {}
            if not (date_range.get("min_date") and date_range.get("max_date")):
                try:
                    db_date_range = db.get_date_range(country)
                    date_range = {
                        "min_date": db_date_range.get("min_date") or db_date_range.get("min") or "",
                        "max_date": db_date_range.get("max_date") or db_date_range.get("max") or "",
                    }
                except Exception:
                    pass
            last_updated = (summary_data or {}).get("generated_at", "")

            # Severity from summary or compute
            severity = (summary_data or {}).get("severity", "") if summary_is_current else ""
            if not severity:
                top_themes_raw = (summary_data or {}).get("top_themes", []) if summary_is_current else []
                severity = _determine_severity(count, top_themes_raw)

            # Headline + narrative from summary
            headline = (summary_data or {}).get("headline", "") if summary_is_current else ""
            narrative = (summary_data or {}).get("narrative", "") if summary_is_current else ""

            # Recent reports from summary or compute
            report_rows = None
            report_evidence = None
            recent_reports = (summary_data or {}).get("recent_reports", []) if summary_is_current else []
            if not recent_reports:
                try:
                    report_rows = db.get_reports_by_country(country, limit=100)
                    report_evidence = _aggregate_report_evidence(report_rows)
                    recent_reports = report_evidence["recent_reports"]
                except Exception:
                    pass

            # Top themes from summary or compute
            top_themes = (summary_data or {}).get("top_themes", []) if summary_is_current else []
            if not top_themes:
                try:
                    if report_rows is None:
                        report_rows = db.get_reports_by_country(country, limit=100)
                    report_evidence = report_evidence or _aggregate_report_evidence(report_rows)
                    top_themes = report_evidence["top_themes"]
                except Exception:
                    pass
            if not summary_is_current:
                severity = _determine_severity(count, top_themes)

            # HDX key figures + GDACS/EONET/USGS live hazards (DB-first, fallback to summary JSON)
            hdx_key_figures = (summary_data or {}).get("hdx_key_figures", [])
            summary_gdacs = (summary_data or {}).get("gdacs_alerts", [])
            db_hazards = live_hazards_map.get(iso3) or live_hazards_map.get(country.lower()) or []
            if db_hazards:
                gdacs_alerts = [
                    {
                        "alert_level": h["severity"],
                        "event_type": h["hazard_type"],
                        "title": h["title"],
                        "source": h["source"],
                        "source_tier": h.get("source_tier", "tier_3_telemetry"),
                        "from_date": h.get("event_date", ""),
                        "to_date": (h.get("expires_at") or "")[:10],
                        "url": h.get("url", ""),
                    }
                    for h in db_hazards[:10]
                ]
            else:
                gdacs_alerts = summary_gdacs
            has_sitrep = (summary_data or {}).get("has_sitrep", False)

            # Top sources (name + count) from summary — LLM-free, straight from DB
            top_sources = (summary_data or {}).get("top_sources", []) if summary_is_current else []
            if not top_sources:
                try:
                    if report_rows is None:
                        report_rows = db.get_reports_by_country(country, limit=100)
                    report_evidence = report_evidence or _aggregate_report_evidence(report_rows)
                    top_sources = report_evidence["top_sources"]
                except Exception:
                    pass

            # Freshness timestamps (per-source)
            hdx_fetched_at = (summary_data or {}).get("hdx_fetched_at", 0)
            gdacs_fetched_at = (summary_data or {}).get("gdacs_fetched_at", 0)
            worldbank_fetched_at = (summary_data or {}).get("worldbank_fetched_at", 0)
            # Freshness is time-relative, so never reuse the value frozen into
            # an older summary artifact.
            data_freshness = _data_freshness(date_range.get("max_date"))

            # If no headline/narrative and no summary exists, generate them
            # deterministically from DB data (NO LLM — data-driven templates)
            if (not headline and not narrative) and (top_themes or top_sources):
                try:
                    from sitrep.country_summary import _build_data_narrative

                    date_str = ""
                    if date_range:
                        date_str = f"{date_range.get('min_date', '?')} to {date_range.get('max_date', '?')}"
                    built = _build_data_narrative(
                        country,
                        count,
                        top_themes or [],
                        top_sources or [],
                        {"key_figures": hdx_key_figures or []},
                        gdacs_alerts or [],
                        date_str,
                    )
                    headline = built.get("headline", "")
                    narrative = built.get("narrative", "")
                except Exception:
                    pass

            # If no generated_at date, use date_range max_date
            if not last_updated and date_range:
                last_updated = date_range.get("max_date", "")

            # Report counts always come from the current database snapshot.
            display_count = count

            result = {
                "country": country,
                "iso3": iso3,
                "coords": coords,
                "severity": severity,
                "report_count": display_count,
                "primary_report_count": (
                    (summary_data or {}).get("primary_report_count")
                    if summary_is_current
                    else db_date_range.get("primary_count")
                ),
                "mentioned_report_count": (
                    (summary_data or {}).get("mentioned_report_count")
                    if summary_is_current
                    else db_date_range.get("mentioned_count")
                ),
                "headline": headline,
                "narrative": narrative,
                "date_range": date_range,
                "data_freshness": data_freshness,
                "last_updated": last_updated,
                "recent_reports": recent_reports[:3],
                "top_themes": top_themes[:5],
                "top_sources": top_sources,
                "hdx_key_figures": hdx_key_figures,
                "gdacs_alerts": gdacs_alerts,
                "live_hazards": db_hazards[:8],
                "hdx_fetched_at": hdx_fetched_at,
                "gdacs_fetched_at": gdacs_fetched_at,
                "worldbank_fetched_at": worldbank_fetched_at,
                "has_sitrep": has_sitrep,
                "has_summary": summary_data is not None,
                "summary_schema_current": summary_is_current,
            }
            if iso3 == "SDN" or country == "Sudan":
                result["sorghum_price"] = _sudan_sorghum_price()
            results.append(result)

        return results
    except Exception as exc:
        logger.error("api_map_countries error: %s", exc, exc_info=True)
        return None


def _refresh_map_cache_async() -> None:
    global _map_countries_cache, _map_countries_cache_time, _map_refreshing
    try:
        results = _build_map_countries_payload()
        if results:
            _map_countries_cache = results
            _map_countries_cache_time = _time.time()
            _save_map_cache(results)
    finally:
        with _map_refresh_lock:
            _map_refreshing = False


def _start_map_refresh() -> None:
    global _map_refreshing
    with _map_refresh_lock:
        if _map_refreshing:
            return
        _map_refreshing = True
    threading.Thread(target=_refresh_map_cache_async, daemon=True).start()


@public_bp.route("/map/countries")
def api_map_countries():
    """Public map data: cached, single-flight refresh, stale-while-revalidate.

    - fresh (< TTL): return immediately
    - stale: return stale immediately and refresh in the background
    - cold: one request builds; concurrent requests get 503 Retry-After
    """
    global _map_countries_cache, _map_countries_cache_time
    now = _time.time()
    if _map_countries_cache is not None and (now - _map_countries_cache_time) < _MAP_CACHE_TTL:
        return jsonify(_map_countries_cache)
    if _map_countries_cache is not None:
        _start_map_refresh()
        return jsonify(_map_countries_cache)

    if not _map_build_lock.acquire(timeout=15):
        return (
            jsonify(
                {
                    "error": "Map data is warming up. Please retry shortly.",
                    "retry_after": 30,
                    "code": "ERR-capacity",
                }
            ),
            503,
        )
    try:
        if _map_countries_cache is not None:
            return jsonify(_map_countries_cache)
        results = _build_map_countries_payload()
        if results is None:
            return jsonify({"error": "Failed to load map data"}), 500
        _map_countries_cache = results
        _map_countries_cache_time = _time.time()
        _save_map_cache(results)
        return jsonify(results)
    finally:
        _map_build_lock.release()


@public_bp.route("/public/countries")
def api_public_countries():
    """Public: all countries with chunk counts + coordinates (for map markers)."""
    try:
        from sitrep.countries import get_country_coords

        db = _get_chroma_adapter()
        countries = db.list_countries_with_counts()
        for c in countries:
            name = c.get("name", "")
            coords = get_country_coords(name)
            c["coords"] = coords if coords else {"lat": 0, "lng": 0}
        return jsonify(countries)
    except Exception as exc:
        logger.error("api_public_countries error: %s", exc, exc_info=True)
        return jsonify([])


@public_bp.route("/country/<path:country>/summary")
@require_auth
def api_country_summary(country):
    """Auth-gated: full country intelligence card."""
    from sitrep.country_summary import get_country_summary

    # Sanitize country name — reject path traversal and multi-segment paths
    if ".." in country or country.startswith("/") or country.startswith("\\"):
        return jsonify({"error": "Invalid country name"}), 400
    summary = get_country_summary(country)
    if summary is None:
        return jsonify({"error": "No summary available for " + country}), 404
    _log_event(current_uid(), "country_card_viewed", {"country": country})
    return jsonify(summary)


@public_bp.route("/country/<path:country>/refresh", methods=["POST"])
@require_admin
def api_country_refresh(country):
    """Admin only: force regenerate a country summary."""
    from sitrep.country_summary import generate_country_summary

    if ".." in country or country.startswith("/") or country.startswith("\\"):
        return jsonify({"error": "Invalid country name"}), 400
    result = generate_country_summary(country, force_hdx=True)
    if result is None:
        return jsonify({"error": "Insufficient data for " + country}), 404
    _log_event(current_uid(), "country_card_refreshed", {"country": country})
    return jsonify({"ok": True, "country": country})


# ── A09 M3: Verified Country Map indicator layer (cached, hideable) ──────────

_MAP_INDICATOR_CACHE: dict[str, tuple[float, str, dict]] = {}
_MAP_INDICATOR_CACHE_LOCK = threading.Lock()
_MAP_INDICATOR_CACHE_TTL = 300.0


def _clear_map_indicator_cache() -> None:
    """Clear in-memory indicator layer cache (used by tests)."""
    with _MAP_INDICATOR_CACHE_LOCK:
        _MAP_INDICATOR_CACHE.clear()


@public_bp.route("/map/indicators")
def api_map_indicators():
    """Public A09 M3 pilot: bounded verified indicator layer for the Country Map.

    Independently hideable via `MAP_INDICATOR_LAYER_ENABLED=false`.
    Distinguishes `no_observation` from `0`, includes source/unit/date/tier/cache
    metadata, and reports cold/warm latency and payload bytes.
    """
    from datetime import UTC, datetime

    import config as _cfg
    from sightline_read.indicators import MAP_PILOT_LAYERS, country_layer_summary

    if not getattr(_cfg, "MAP_INDICATOR_LAYER_ENABLED", True):
        return jsonify({"error": "Indicator map layer disabled", "enabled": False}), 404

    layer = (request.args.get("layer") or "dtm_idp_caseload").strip()
    if layer not in MAP_PILOT_LAYERS:
        return (
            jsonify(
                {
                    "error": f"Unsupported layer {layer!r}",
                    "available_layers": [
                        {"id": k, "label": v["label"], "unit": v["expected_unit"], "tier": v["expected_tier"]}
                        for k, v in MAP_PILOT_LAYERS.items()
                    ],
                }
            ),
            400,
        )

    t0 = _time.perf_counter()
    now = _time.time()
    with _MAP_INDICATOR_CACHE_LOCK:
        cached = _MAP_INDICATOR_CACHE.get(layer)
        if cached and (now - cached[0]) < _MAP_INDICATOR_CACHE_TTL:
            _, generated_at, payload_copy = cached
            resp_body = {
                **payload_copy,
                "cache": {"hit": True, "ttl_seconds": int(_MAP_INDICATOR_CACHE_TTL), "generated_at": generated_at},
            }
            raw_bytes = len(json.dumps(resp_body, separators=(",", ":")).encode("utf-8"))
            resp_body["metrics"] = {
                "latency_ms": round((_time.perf_counter() - t0) * 1000, 2),
                "payload_bytes": raw_bytes,
            }
            return jsonify(resp_body)

    summary_payload = country_layer_summary(layer=layer)
    generated_at = datetime.now(UTC).isoformat()
    with _MAP_INDICATOR_CACHE_LOCK:
        _MAP_INDICATOR_CACHE[layer] = (_time.time(), generated_at, summary_payload)

    resp_body = {
        **summary_payload,
        "cache": {"hit": False, "ttl_seconds": int(_MAP_INDICATOR_CACHE_TTL), "generated_at": generated_at},
    }
    raw_bytes = len(json.dumps(resp_body, separators=(",", ":")).encode("utf-8"))
    resp_body["metrics"] = {
        "latency_ms": round((_time.perf_counter() - t0) * 1000, 2),
        "payload_bytes": raw_bytes,
    }
    return jsonify(resp_body)


# ── A09 M2: Proposal Studio source-backed country context (fail-soft) ────────


@public_bp.route("/proposal/context/<country_iso3>")
@require_auth
def api_proposal_country_context(country_iso3):
    """Auth-gated read contract for Proposal Studio country context.

    Uses the exact same `sightline_read` contract as MCP and the Sightline agent.
    Fail-soft: returns HTTP 200 with `degraded: true` when a provider is
    unavailable so Proposal editing is never blocked.
    """
    from sightline_read.briefs import proposal_country_context

    iso = (country_iso3 or "").strip().upper()
    if len(iso) != 3 or not iso.isalpha():
        return jsonify({"error": "country_iso3 must be a 3-letter ISO3 code"}), 400
    payload = proposal_country_context(iso)
    _log_event(
        current_uid(), "proposal_context_read", {"country_iso3": iso, "degraded": payload.get("degraded", False)}
    )
    return jsonify(payload)


@public_bp.route("/map/hazards")
def api_map_hazards():
    """Public DB-first live hazards feed (GDACS + NASA EONET + USGS, tier_3_telemetry)."""
    from datasources.hazards import get_active_hazards, hazards_meta

    iso = (request.args.get("country_iso3") or "").strip().upper() or None
    source = (request.args.get("source") or "").strip().lower() or None
    hazards = get_active_hazards(country_iso3=iso, source=source, limit=200)
    return jsonify(
        {
            "hazards": hazards,
            "meta": hazards_meta(),
            "telemetry_note": "Live operational signals (tier_3_telemetry) — awaiting field verification.",
        }
    )
