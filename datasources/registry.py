"""
datasources — Sightline data-source platform.

Every external source Sightline can ingest from or query is declared **once**
here as a `SourceSpec`. Adding a source is a registry entry plus its client/
tools module — the admin health view, docs and the agent's capability listing
derive from this registry, so nothing drifts.

Two orthogonal classifications live on every spec:

* `category` — what the source *is* (corpus / statistics / context / media /
  mcp), used for grouping in the UI and docs.
* `tier` — how much the numbers may be trusted, from the owner's data-quality
  brief (docs/DATA_SOURCES_BRIEF_TR.md, summarised in docs/DATA_INTEGRATION_PLAN.md):
    - `tier_1_core`       deterministic numbers that SITREP may quote directly
    - `tier_2_context`    analytical background / cause-effect
    - `tier_3_telemetry`  unverified early-warning signals; reports must place
                          them in a separate "live operational signals" block
                          marked "awaiting field verification"

`integrated` distinguishes sources that are wired today from sources that are
declared for the roadmap (visible in the admin view, no client yet).

This module is intentionally declarative: it never makes network calls and
never imports client modules.

MCP servers are described separately via `mcp_status()` because their set is
runtime-configurable (MCP_SERVERS_JSON + /api/admin/mcp/reload).
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Data-quality tiers (owner brief §3). Order matters: index 0 is most trusted.
TIERS = ("tier_1_core", "tier_2_context", "tier_3_telemetry")
MEASURE_TYPES = ("stock", "flow", "index", "signal", "rate")
VALID_CATEGORIES = ("corpus", "statistics", "context", "media", "reference", "mcp")


@dataclass(frozen=True)
class SourceSpec:
    """Declarative description of one external data source."""

    key: str
    label: str
    category: str  # corpus | statistics | context | media | reference | mcp
    tier: str = "tier_2_context"
    # Dominant measurement kind (per-point overrides are stored on the point).
    measure_type: str = "index"
    docs_url: str = ""
    # All of these env vars must be non-empty for the source to be usable.
    auth_env: tuple[str, ...] = field(default_factory=tuple)
    # Env flags that must be truthy (e.g. feature gates like GIEWS_ENABLED).
    enable_env: tuple[str, ...] = field(default_factory=tuple)
    keyless: bool = False
    rate_limit: str = ""
    cache_ttl_s: int = 0
    # True when this source is an INGESTION CHANNEL into the report corpus.
    # (`reports.source` stores the PUBLISHING ORGANIZATION, e.g. "UNHCR",
    #  not the API channel — ReliefWeb is the channel, orgs are the rows.)
    feeds_corpus: bool = False
    # Wired today vs. declared for the roadmap.
    integrated: bool = True
    # Access mechanism: "rest" | "mcp" | "csv" — shown in the admin view.
    transport: str = "rest"
    # Public https landing page used as the citation when a stored point has
    # no record-level source_url (datasources/provenance.py).
    citation_url: str = ""
    # Sync-clock SLA in seconds (spec §2.4); 0/0 = not tracked (datasources/freshness.py).
    freshness_ttl_s: int = 0
    hard_max_age_s: int = 0
    notes: str = ""

    @property
    def env_names(self) -> tuple[str, ...]:
        return self.auth_env + self.enable_env


SOURCES: tuple[SourceSpec, ...] = (
    # ── Integrated: report corpus ───────────────────────────────────────────
    SourceSpec(
        key="reliefweb",
        label="ReliefWeb",
        category="corpus",
        tier="tier_1_core",
        measure_type="signal",
        docs_url="https://apidoc.reliefweb.int/",
        citation_url="https://reliefweb.int/",
        freshness_ttl_s=93600,
        hard_max_age_s=259200,
        auth_env=("RELIEFWEB_APPNAME",),
        rate_limit="1000 req/day (appname quota)",
        feeds_corpus=True,
        notes="Primary report corpus: titles, dates, countries, themes, PDF/HTML.",
    ),
    # ── Integrated: statistics ──────────────────────────────────────────────
    SourceSpec(
        key="hdx",
        label="HDX (HAPI v2)",
        category="statistics",
        tier="tier_1_core",
        measure_type="stock",
        docs_url="https://hapi.humdata.org/docs",
        citation_url="https://data.humdata.org/",
        freshness_ttl_s=604800,
        hard_max_age_s=2592000,
        auth_env=("HDX_APP_IDENTIFIER",),
        rate_limit="60 req/min client limit",
        notes="Refugees, IDPs, funding, conflict, food security, WFP food prices, national risk.",
    ),
    SourceSpec(
        key="wfp_vam",
        label="WFP VAM (Market Prices via HDX HAPI)",
        category="statistics",
        tier="tier_1_core",
        measure_type="index",
        docs_url="https://databridges.vam.wfp.org/",
        citation_url="https://data.humdata.org/organization/wfp",
        freshness_ttl_s=604800,
        hard_max_age_s=1814400,
        auth_env=("HDX_APP_IDENTIFIER",),
        rate_limit="60 req/min client limit (via HDX HAPI)",
        notes="WFP Market Monitor staple commodity prices via HDX HAPI; direct DataBridges OAuth2 (mVAM FCS/rCSI/CARI) optional.",
    ),
    SourceSpec(
        key="calp_network",
        label="CALP Network (CVA Standards & Publications)",
        category="reference",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://www.calpnetwork.org/publication/cash-and-voucher-assistance-cva-minimum-standards/",
        citation_url="https://www.calpnetwork.org/",
        keyless=True,
        transport="rest",
        integrated=True,
        notes="CVA Minimum Standards (2024), Glossary, and MEB guidance (curated reference pack + ReliefWeb CALP publications).",
    ),
    SourceSpec(
        key="acled",
        label="ACLED",
        category="statistics",
        tier="tier_1_core",
        measure_type="flow",
        docs_url="https://acleddata.com/api-documentation/",
        citation_url="https://acleddata.com/",
        auth_env=("ACLED_EMAIL", "ACLED_PASSWORD"),
        rate_limit="per API plan",
        notes="Conflict events and fatalities (email+password session or API key).",
    ),
    SourceSpec(
        key="fts",
        label="OCHA FTS",
        category="statistics",
        tier="tier_1_core",
        measure_type="flow",
        docs_url="https://api.hpc.tools/docs/v1/",
        citation_url="https://fts.unocha.org/",
        freshness_ttl_s=86400,
        hard_max_age_s=259200,
        keyless=True,
        rate_limit="hourly keyless cap (unpublished)",
        notes=(
            "Primary funding source: per-appeal requirements, received, pledged and sector funding. "
            "An optional client ID and password (FTS_CLIENT_ID, FTS_CLIENT_PASSWORD) may be sent as HTTP Basic; "
            "the source works without them."
        ),
    ),
    SourceSpec(
        key="unhcr",
        label="UNHCR (API)",
        category="statistics",
        tier="tier_1_core",
        measure_type="stock",
        docs_url="https://api.unhcr.org/docs/",
        citation_url="https://www.unhcr.org/refugee-statistics/",
        auth_env=("UNHCR_API_KEY",),
        rate_limit="per key",
        notes="Refugee and persons-of-concern statistics.",
    ),
    SourceSpec(
        key="worldbank",
        label="World Bank",
        category="statistics",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://datahelpdesk.worldbank.org/knowledgebase/topics/125589",
        citation_url="https://data.worldbank.org/",
        keyless=True,
        notes="Macro/development indicators for pre-crisis baselines.",
    ),
    SourceSpec(
        key="giews",
        label="FAO GIEWS",
        category="statistics",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://www.fao.org/giews/en/",
        citation_url="https://www.fao.org/giews/en/",
        keyless=True,
        enable_env=("GIEWS_ENABLED",),
        notes="Food price data — schema verification pending; ships disabled.",
    ),
    # ── Integrated: context / hazards ───────────────────────────────────────
    SourceSpec(
        key="gdacs",
        label="GDACS",
        category="context",
        tier="tier_2_context",
        measure_type="signal",
        docs_url="https://www.gdacs.org/",
        citation_url="https://www.gdacs.org/",
        freshness_ttl_s=10800,
        hard_max_age_s=86400,
        keyless=True,
        cache_ttl_s=900,
        notes="Official disaster alerts (earthquakes, floods, cyclones...).",
    ),
    SourceSpec(
        key="weather",
        label="Open-Meteo",
        category="context",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://open-meteo.com/en/docs",
        citation_url="https://open-meteo.com/",
        keyless=True,
        notes="Forecast, geocoding, air quality (keyless).",
    ),
    SourceSpec(
        key="firms",
        label="NASA FIRMS",
        category="context",
        tier="tier_3_telemetry",
        measure_type="signal",
        docs_url="https://firms.modaps.eosdis.nasa.gov/api/",
        citation_url="https://firms.modaps.eosdis.nasa.gov/",
        auth_env=("FIRMS_MAP_KEY",),
        notes="Active fire detections / thermal anomalies — telemetry tier.",
    ),
    SourceSpec(
        key="overpass",
        label="OpenStreetMap (Overpass)",
        category="context",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://wiki.openstreetmap.org/wiki/Overpass_API",
        citation_url="https://www.openstreetmap.org/",
        keyless=True,
        rate_limit="2 mirrors, politeness required",
        notes="Nearby infrastructure (hospitals, shelters, water points...).",
    ),
    # ── Integrated: keyless additions (core-focus pivot) ────────────────────
    SourceSpec(
        key="frankfurter",
        label="Frankfurter FX (ECB)",
        category="statistics",
        tier="tier_1_core",
        measure_type="rate",
        docs_url="https://frankfurter.dev",
        citation_url="https://frankfurter.dev/",
        keyless=True,
        cache_ttl_s=3600,
        notes="Central-bank reference rates for MPCA purchasing power and local "
        "procurement; FX conversion only, never a crisis figure.",
    ),
    SourceSpec(
        key="eonet",
        label="NASA EONET",
        category="context",
        tier="tier_3_telemetry",
        measure_type="signal",
        docs_url="https://eonet.gsfc.nasa.gov/docs/v3",
        citation_url="https://eonet.gsfc.nasa.gov/",
        freshness_ttl_s=10800,
        hard_max_age_s=86400,
        keyless=True,
        cache_ttl_s=900,
        notes="Satellite-detected natural events (wildfires, storms, volcanoes, "
        "floods). Early-warning signals only — field verification required.",
    ),
    SourceSpec(
        key="usgs",
        label="USGS Earthquakes",
        category="context",
        tier="tier_3_telemetry",
        measure_type="signal",
        docs_url="https://earthquake.usgs.gov/fdsnws/event/1/",
        citation_url="https://earthquake.usgs.gov/earthquakes/",
        freshness_ttl_s=10800,
        hard_max_age_s=86400,
        keyless=True,
        cache_ttl_s=900,
        notes="Global M5.0+ earthquakes (canonical record when EMSC reports the same event).",
    ),
    SourceSpec(
        key="emsc",
        label="EMSC Earthquakes",
        category="context",
        tier="tier_3_telemetry",
        measure_type="signal",
        docs_url="https://www.seismicportal.eu/fdsn-wsevent.html",
        citation_url="https://www.emsc-csem.org/",
        freshness_ttl_s=10800,
        hard_max_age_s=86400,
        keyless=True,
        cache_ttl_s=900,
        notes="European-Mediterranean Seismological Centre: faster, lower-magnitude (M4.5+) coverage, "
        "strongest for Türkiye and the Mediterranean. Duplicates of USGS events are dropped.",
    ),
    SourceSpec(
        key="imf_datamapper",
        label="IMF DataMapper",
        category="statistics",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://www.imf.org/external/datamapper/api/help",
        citation_url="https://www.imf.org/external/datamapper/",
        keyless=True,
        cache_ttl_s=86400,
        integrated=True,
        notes="Real GDP growth, GDP, inflation and population — economic context, not a headline crisis figure.",
    ),
    # ── Integrated: media ───────────────────────────────────────────────────
    SourceSpec(
        key="news",
        label="NewsAPI",
        category="media",
        tier="tier_3_telemetry",
        measure_type="signal",
        docs_url="https://newsapi.org/docs",
        citation_url="https://newsapi.org/",
        auth_env=("NEWS_API_KEY",),
        notes="News search and headlines — unverified media signal.",
    ),
    # ── Declared (roadmap): humanitarian core, tier 1 ───────────────────────
    SourceSpec(
        key="unhcr_population",
        label="UNHCR Refugee Data Finder (public API)",
        category="statistics",
        tier="tier_1_core",
        measure_type="stock",
        docs_url="https://api.unhcr.org/population/v1/population/",
        citation_url="https://www.unhcr.org/refugee-statistics/",
        freshness_ttl_s=604800,
        hard_max_age_s=2592000,
        keyless=True,
        cache_ttl_s=86400,
        integrated=True,
        notes="Official UNHCR refugees/asylum-seekers/IDPs/returns by origin, keyless. "
        "Cross-checks HDX/DTM rather than merging with them.",
    ),
    SourceSpec(
        key="iom_dtm",
        label="IOM DTM Data (MCP)",
        category="statistics",
        tier="tier_1_core",
        measure_type="stock",
        docs_url="https://dtm.iom.int/",
        citation_url="https://dtm.iom.int/",
        freshness_ttl_s=604800,
        hard_max_age_s=2592000,
        keyless=True,
        transport="mcp",
        integrated=True,
        notes="Admin-2 P-code IDP baseline + HNA. Rounds must never be summed; "
        "HNA percentages must never be multiplied into exact people counts.",
    ),
    SourceSpec(
        key="unhcr_refugees_mcp",
        label="UNHCR Refugees (MCP)",
        category="statistics",
        tier="tier_1_core",
        measure_type="stock",
        docs_url="https://github.com/cyanheads/unhcr-refugees-mcp-server",
        citation_url="https://www.unhcr.org/refugee-statistics/",
        keyless=True,
        transport="mcp",
        integrated=False,
        notes="Post-1951 refugee stocks, demographics, nowcasting, asylum "
        "decisions, UNRWA/IDMC series. Stock vs flow and individuals vs cases "
        "must never be merged.",
    ),
    SourceSpec(
        key="ipc",
        label="CH-IPC",
        category="statistics",
        tier="tier_1_core",
        measure_type="stock",
        docs_url="https://www.ipcinfo.org/",
        citation_url="https://www.ipcinfo.org/",
        auth_env=("IPC_API_KEY",),
        integrated=False,
        notes="Acute food insecurity phases by admin area / camp (Phase 3+).",
    ),
    SourceSpec(
        key="ucdp",
        label="UCDP GED",
        category="statistics",
        tier="tier_1_core",
        measure_type="flow",
        docs_url="https://ucdp.uu.se/apidocs/",
        citation_url="https://ucdp.uu.se/",
        auth_env=("UCDP_API_TOKEN",),
        integrated=False,
        notes="Academic-standard geocoded conflict events and fatalities (annual + monthly candidate datasets).",
    ),
    SourceSpec(
        key="copernicus_ems",
        label="Copernicus EMS Rapid Mapping",
        category="context",
        tier="tier_2_context",
        measure_type="signal",
        docs_url="https://mapping.emergency.copernicus.eu/about/how-to-harvest-cems-mapping-data/emergency-response-data/",
        citation_url="https://rapidmapping.emergency.copernicus.eu/",
        freshness_ttl_s=10800,
        hard_max_age_s=86400,
        keyless=True,
        cache_ttl_s=900,
        notes="EU emergency satellite-mapping activations (open, or events in the last 30 days), "
        "refreshed hourly with the hazard feeds; each links to its damage-assessment maps.",
    ),
    # ── Declared (roadmap): analytical context, tier 2 ──────────────────────
    SourceSpec(
        key="acaps",
        label="ACAPS",
        category="statistics",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://api.acaps.org",
        citation_url="https://www.acaps.org/",
        auth_env=("ACAPS_API_KEY",),
        integrated=False,
        notes="INFORM Severity scores + daily analyst assessments; crisis severity ranking and briefing openings.",
    ),
    SourceSpec(
        key="imf_portwatch",
        label="IMF PortWatch",
        category="statistics",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://portwatch.imf.org/",
        citation_url="https://portwatch.imf.org/",
        keyless=True,
        integrated=False,
        notes="Daily port/strait trade volumes; use 7- or 14-day moving averages — daily series are noisy.",
    ),
    SourceSpec(
        key="who_gho",
        label="WHO Global Health Observatory",
        category="statistics",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://www.who.int/data/gho",
        citation_url="https://www.who.int/data/gho",
        keyless=True,
        transport="rest",  # WHO GHO is a REST OData client, not an MCP server
        integrated=True,
        notes="Health-sector baseline indicators (OData).",
    ),
    SourceSpec(
        key="iati",
        label="IATI Datastore v3",
        category="statistics",
        tier="tier_2_context",
        measure_type="flow",
        docs_url="https://iatistandard.org/en/iati-tools-and-resources/",
        citation_url="https://iatistandard.org/",
        auth_env=("IATI_API_KEY",),
        integrated=False,
        notes="Non-UN bilateral/NGO funding flows; local currency conversion must happen on our side.",
    ),
    SourceSpec(
        key="fewsnet",
        label="FEWS NET FDW",
        category="statistics",
        tier="tier_2_context",
        measure_type="index",
        docs_url="https://fdw.fews.net/api",
        citation_url="https://fews.net/",
        auth_env=("FEWSNET_TOKEN",),
        integrated=False,
        notes="Market food prices, livelihood zones, IPC projections (GeoJSON, as_of_date aware).",
    ),
    SourceSpec(
        key="ifrc_go",
        label="IFRC GO",
        category="statistics",
        tier="tier_1_core",
        measure_type="flow",
        docs_url="https://go.ifrc.org",
        citation_url="https://go.ifrc.org/",
        keyless=True,
        integrated=True,
        notes="140+ active DREF operations, emergency appeals, historical disaster records.",
    ),
    SourceSpec(
        key="idmc",
        label="IDMC IDU / GIDD",
        category="statistics",
        tier="tier_1_core",
        measure_type="flow",
        docs_url="https://www.internal-displacement.org/",
        citation_url="https://www.internal-displacement.org/database/",
        freshness_ttl_s=604800,
        hard_max_age_s=2592000,
        keyless=True,
        integrated=True,
        notes="New displacements (flow) via HDX daily CSV (IDU) and annual GIDD series.",
    ),
    SourceSpec(
        key="ipc_hapi",
        label="IPC Phase 3+ (via HDX HAPI)",
        category="statistics",
        tier="tier_1_core",
        measure_type="stock",
        docs_url="https://hapi.humdata.org/docs",
        citation_url="https://www.ipcinfo.org/",
        freshness_ttl_s=604800,
        hard_max_age_s=2592000,
        auth_env=("HDX_APP_IDENTIFIER",),
        integrated=True,
        notes="National IPC/CH Phase 3+ population, current analysis, via HDX HAPI.",
    ),
    # ── Declared (roadmap): telemetry / early warning, tier 3 ───────────────
    SourceSpec(
        key="cloudflare_radar",
        label="Cloudflare Radar",
        category="context",
        tier="tier_3_telemetry",
        measure_type="signal",
        docs_url="https://radar.cloudflare.com/",
        citation_url="https://radar.cloudflare.com/",
        auth_env=("CLOUDFLARE_RADAR_TOKEN",),
        transport="mcp",
        integrated=False,
        notes="Internet outages by country/city + cause. API data is "
        "CC BY-NC 4.0 — licence check required for commercial use.",
    ),
    SourceSpec(
        key="ioda",
        label="IODA (Georgia Tech)",
        category="context",
        tier="tier_3_telemetry",
        measure_type="signal",
        docs_url="https://ioda.inetintel.cc.gatech.edu/",
        citation_url="https://ioda.inetintel.cc.gatech.edu/",
        keyless=True,
        integrated=False,
        notes="BGP / active-probe / telescope outage alarms — licence-clean cross-validation for Cloudflare Radar.",
    ),
    SourceSpec(
        key="gdelt",
        label="GDELT 2.0 DOC",
        category="media",
        tier="tier_3_telemetry",
        measure_type="signal",
        docs_url="https://blog.gdeltproject.org/gdelt-doc-2-0-api-debuts/",
        citation_url="https://www.gdeltproject.org/",
        freshness_ttl_s=10800,
        hard_max_age_s=86400,
        keyless=True,
        cache_ttl_s=900,
        notes="Hourly keyword-matched news headlines for GDELT_COUNTRIES (humanitarian terms), "
        "stored 14 days in news_signals; unverified media signals, never stated as fact.",
    ),
)

_BY_KEY: dict[str, SourceSpec] = {s.key: s for s in SOURCES}


def all_sources() -> tuple[SourceSpec, ...]:
    return SOURCES


def get_source(key: str) -> SourceSpec | None:
    return _BY_KEY.get(key)


def integrated_sources() -> tuple[SourceSpec, ...]:
    return tuple(s for s in SOURCES if s.integrated)


# ── Configuration state ─────────────────────────────────────────────────────


def _value(env_name: str) -> str:
    """Resolve an env var through config (single source of truth) then os.environ."""
    # Env-only: the MCP service runs without the product config, and the product
    # itself exposes these values through the environment anyway.
    return os.getenv(env_name, "")


def is_configured(spec: SourceSpec) -> bool:
    """All required auth env vars present, and no enable-flag is false."""
    for env_name in spec.enable_env:
        raw = _value(env_name).strip().lower()
        if raw in ("", "0", "false", "no"):
            return False
    if spec.keyless and not spec.auth_env:
        return True
    return all(_value(env_name).strip() for env_name in spec.auth_env)


def status() -> list[dict]:
    """Per-source configuration snapshot (never returns secret values)."""
    out = []
    for spec in SOURCES:
        missing = [e for e in spec.auth_env if not _value(e).strip()]
        blocked_by = [e for e in spec.enable_env if _value(e).strip().lower() in ("", "0", "false", "no")]
        out.append(
            {
                "key": spec.key,
                "label": spec.label,
                "category": spec.category,
                "tier": spec.tier,
                "measure_type": spec.measure_type,
                "transport": spec.transport,
                "integrated": spec.integrated,
                "configured": is_configured(spec),
                "keyless": spec.keyless,
                "missing_env": missing,
                "disabled_by": blocked_by,
                "rate_limit": spec.rate_limit,
                "docs_url": spec.docs_url,
            }
        )
    return out


# ── Corpus state ───────────────────────────────────────────────────────────


def corpus_stats(db_path: str | None = None) -> dict:
    """Report-corpus snapshot: volume, publisher coverage, freshness.

    `reports.source` holds the PUBLISHING ORGANIZATION (UNHCR, IOM, OCHA…),
    which is what operators actually care about — the ingestion channel is
    ReliefWeb. Returns top publishers only, so the payload stays readable
    even with hundreds of organizations.

    Never raises — a missing/locked DB yields an empty snapshot.
    """
    snapshot: dict = {
        "total_reports": 0,
        "publishers_total": 0,
        "latest_date": "",
        "top_publishers": [],
    }
    try:
        path = db_path or os.getenv("DB_PATH", "reliefweb.db")
        conn = sqlite3.connect(path, timeout=5)
        try:
            conn.row_factory = sqlite3.Row
            total = conn.execute("SELECT COUNT(*) AS c FROM reports").fetchone()["c"]
            latest = conn.execute("SELECT MAX(date) AS d FROM reports").fetchone()["d"]
            rows = conn.execute(
                "SELECT source, COUNT(*) AS c, MAX(date) AS latest "
                "FROM reports GROUP BY source ORDER BY c DESC LIMIT 12"
            ).fetchall()
            publishers = conn.execute("SELECT COUNT(DISTINCT source) AS c FROM reports").fetchone()["c"]
            snapshot["total_reports"] = int(total)
            snapshot["latest_date"] = latest or ""
            snapshot["publishers_total"] = int(publishers)
            snapshot["top_publishers"] = [
                {
                    "name": r["source"] or "(unknown)",
                    "count": int(r["c"]),
                    "latest_date": r["latest"] or "",
                }
                for r in rows
            ]
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 — diagnostics must never break a request
        logger.debug("corpus_stats unavailable: %s", exc)
    return snapshot


def mcp_status() -> dict:
    """Runtime MCP servers + loaded tools (dynamic registry)."""
    try:
        from mcp_integration import MCP_TOOL_SERVERS, MCP_TOOLS, _configure_servers

        servers = sorted(_configure_servers().keys())
        tools = len(MCP_TOOLS or [])
        per_server: dict[str, int] = {}
        for name in (MCP_TOOL_SERVERS or {}).values():
            per_server[name] = per_server.get(name, 0) + 1
        return {"servers": servers, "tools": tools, "tools_per_server": per_server}
    except Exception as exc:  # noqa: BLE001
        logger.debug("mcp_status unavailable: %s", exc)
        return {"servers": [], "tools": 0, "tools_per_server": {}}


def indicator_status() -> dict:
    """Indicator-store summary (tier/measure distribution, freshness)."""
    try:
        from datasources.indicators import summary as _indicator_summary

        return _indicator_summary()
    except Exception as exc:  # noqa: BLE001
        logger.debug("indicator_status unavailable: %s", exc)
        return {}


def ingest_runs_status(limit: int = 5) -> dict:
    """Compact per-source ingest run state from the A04 run ledger.

    Lazy import + guard: indicators.db (and its additive ledger tables) may be
    missing or locked on a dev box or mid promote/rollback, and the admin
    Sources payload must still render. On failure this returns a compact
    ``{"status": "unavailable", "reason": ...}`` block instead of raising.
    """
    try:
        from reliefweb_api.ingest_status import indicator_source_status

        return indicator_source_status(limit=limit)
    except Exception as exc:  # noqa: BLE001 — diagnostics must never break a request
        logger.debug("ingest_runs_status unavailable: %s", exc)
        return {
            "available": False,
            "status": "unavailable",
            "reason": f"{type(exc).__name__}: {exc}",
            "instrumented_sources": [],
            "sources": {},
            "run_history": [],
        }


def health_report() -> dict:
    """Single payload for the admin Sources view."""
    sources = status()
    configured = sum(1 for s in sources if s["configured"])
    integrated = sum(1 for s in sources if s["integrated"])
    return {
        "sources": sources,
        "summary": {
            "total": len(sources),
            "configured": configured,
            "missing": len(sources) - configured,
            "integrated": integrated,
            "declared": len(sources) - integrated,
        },
        "corpus": corpus_stats(),
        "mcp": mcp_status(),
        "indicators": indicator_status(),
        # A04 additive: did the instrumented source downloads actually run?
        "ingest_runs": ingest_runs_status(),
    }
