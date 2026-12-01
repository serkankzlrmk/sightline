"""
datasources — Sightline data-source platform.

Every external source Sightline can ingest from or query is declared **once**
here as a `SourceSpec`. Adding a source is a registry entry plus its client/
tools module — the admin health view, docs and the agent's capability listing
derive from this registry, so nothing drifts.

This module is intentionally declarative: it never makes network calls and
never imports the client modules (that keeps import time and failures
isolated). It only answers:

    - is the source configured (keys present)?
    - is it enabled (feature flag)?
    - what does the corpus look like for it (report counts, freshness)?

MCP servers are listed separately via `mcp_status()` because their set is
runtime-configurable (MCP_SERVERS_JSON + /api/admin/mcp/reload).

Candidate sources under evaluation for the core-focus roadmap
(docs/ROADMAP_CORE_FOCUS.md, Phase 3) get added here once the owner picks them.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourceSpec:
    """Declarative description of one external data source."""

    key: str
    label: str
    category: str  # corpus | statistics | context | media | reference | mcp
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
    notes: str = ""

    @property
    def env_names(self) -> tuple[str, ...]:
        return self.auth_env + self.enable_env


SOURCES: tuple[SourceSpec, ...] = (
    # ── Report corpus (ingested into reliefweb.db) ─────────────────────────
    SourceSpec(
        key="reliefweb",
        label="ReliefWeb",
        category="corpus",
        docs_url="https://apidoc.reliefweb.int/",
        auth_env=("RELIEFWEB_APPNAME",),
        rate_limit="1000 req/day (appname quota)",
        feeds_corpus=True,
        notes="Primary report corpus: titles, dates, countries, themes, PDF/HTML.",
    ),
    SourceSpec(
        key="hdx",
        label="HDX (HAPI)",
        category="statistics",
        docs_url="https://hapi.humdata.org/docs",
        auth_env=("HDX_APP_IDENTIFIER",),
        rate_limit="10 req/min",
        notes="Refugees, IDPs, funding, conflict, food security, national risk.",
    ),
    SourceSpec(
        key="acled",
        label="ACLED",
        category="statistics",
        docs_url="https://acleddata.com/api-documentation/",
        auth_env=("ACLED_EMAIL", "ACLED_PASSWORD"),
        rate_limit="per API plan",
        notes="Conflict events and fatalities (email+password session or API key).",
    ),
    SourceSpec(
        key="fts",
        label="OCHA FTS",
        category="statistics",
        docs_url="https://fts.unocha.org/api/v1/",
        keyless=True,
        rate_limit="generous public",
        notes="Humanitarian funding plans, requirements vs funded.",
    ),
    SourceSpec(
        key="unhcr",
        label="UNHCR",
        category="statistics",
        docs_url="https://api.unhcr.org/docs/",
        auth_env=("UNHCR_API_KEY",),
        rate_limit="per key",
        notes="Refugee and persons-of-concern statistics.",
    ),
    # ── Context / hazards ──────────────────────────────────────────────────
    SourceSpec(
        key="gdacs",
        label="GDACS",
        category="context",
        docs_url="https://www.gdacs.org/",
        keyless=True,
        cache_ttl_s=900,
        notes="Real-time disaster alerts (earthquakes, floods, cyclones...).",
    ),
    SourceSpec(
        key="weather",
        label="Open-Meteo",
        category="context",
        docs_url="https://open-meteo.com/en/docs",
        keyless=True,
        notes="Forecast, geocoding, air quality (keyless).",
    ),
    SourceSpec(
        key="firms",
        label="NASA FIRMS",
        category="context",
        docs_url="https://firms.modaps.eosdis.nasa.gov/api/",
        auth_env=("FIRMS_MAP_KEY",),
        notes="Active fire detections.",
    ),
    SourceSpec(
        key="overpass",
        label="OpenStreetMap (Overpass)",
        category="context",
        docs_url="https://wiki.openstreetmap.org/wiki/Overpass_API",
        keyless=True,
        rate_limit="2 mirrors, politeness required",
        notes="Nearby infrastructure (hospitals, shelters, water points...).",
    ),
    SourceSpec(
        key="worldbank",
        label="World Bank",
        category="statistics",
        docs_url="https://datahelpdesk.worldbank.org/knowledgebase/topics/125589",
        keyless=True,
        notes="Macro/development indicators for pre-crisis baselines.",
    ),
    SourceSpec(
        key="giews",
        label="FAO GIEWS",
        category="statistics",
        docs_url="https://www.fao.org/giews/en/",
        keyless=True,
        enable_env=("GIEWS_ENABLED",),
        notes="Food price data — schema verification pending; ships disabled.",
    ),
    # ── Media ──────────────────────────────────────────────────────────────
    SourceSpec(
        key="news",
        label="NewsAPI",
        category="media",
        docs_url="https://newsapi.org/docs",
        auth_env=("NEWS_API_KEY",),
        notes="News search and headlines for crisis coverage.",
    ),
)

_BY_KEY: dict[str, SourceSpec] = {s.key: s for s in SOURCES}


def all_sources() -> tuple[SourceSpec, ...]:
    return SOURCES


def get_source(key: str) -> SourceSpec | None:
    return _BY_KEY.get(key)


# ── Configuration state ─────────────────────────────────────────────────────


def _value(env_name: str) -> str:
    """Resolve an env var through config (single source of truth) then os.environ."""
    try:
        from config import config as _cfg

        val = getattr(_cfg, env_name, None)
        if val is not None and not isinstance(val, bool):
            return str(val)
        if isinstance(val, bool):
            return "true" if val else ""
    except Exception:  # config unavailable (rare, e.g. stripped import)
        pass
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
        from config import DB_PATH

        path = db_path or str(DB_PATH)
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


def health_report() -> dict:
    """Single payload for the admin Sources view.

    {"sources": [...], "summary": {total, configured, missing},
     "corpus": {...}, "mcp": {...}}
    """
    sources = status()
    configured = sum(1 for s in sources if s["configured"])
    return {
        "sources": sources,
        "summary": {
            "total": len(sources),
            "configured": configured,
            "missing": len(sources) - configured,
        },
        "corpus": corpus_stats(),
        "mcp": mcp_status(),
    }
