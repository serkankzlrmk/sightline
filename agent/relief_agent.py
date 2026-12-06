"""
Sightline Humanitarian AI Agent - LangGraph based agentic system.
Supports OpenRouter, Google, and Ollama LLM backends with humanitarian data tools.
"""

import logging
import os
import sys
from datetime import date as _date
from typing import Literal

# ============================================================================
# ENVIRONMENT SETUP
# ============================================================================
# Suppress TensorRT "nvinfer_10.dll not found" warnings from ONNX Runtime.
# GPU is still used via CUDAExecutionProvider — TensorRT is an optional extra layer.
# Without these, ONNX retries TensorRT on EVERY embedding call (~3 sec delay each).
os.environ["ORT_LOGGING_LEVEL"] = "3"  # ERROR only (suppress INFO/WARNING)
os.environ["TF_CPP_MIN_LOG_LEVEL"] = "3"
os.environ["ORT_TENSORRT_ENGINE_CACHE_ENABLE"] = "0"
os.environ["ONNXRUNTIME_PROVIDERS"] = "CUDAExecutionProvider,CPUExecutionProvider"

# Suppress SSL warnings (corporate proxy SSL inspection)
import urllib3

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Ensure agent/ and project root are on sys.path so imports resolve
from pathlib import Path as _Path

_AGENT_DIR = str(_Path(__file__).parent.resolve())
_ROOT_DIR = str(_Path(__file__).parent.parent.resolve())
for _p in (_AGENT_DIR, _ROOT_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Load configuration
from model import get_model

from config import config

# ============================================================================
# LOGGING SETUP
# ============================================================================
logging.basicConfig(level=config.LOG_LEVEL, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

# ============================================================================
# LANGCHAIN IMPORTS
# ============================================================================
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.graph import START, MessagesState, StateGraph

try:
    from agent.prompts import get_prompt_version as get_prompt_version
    from agent.prompts import load_system_base
    from agent.tool_resilience import invoke_tool
except ImportError:  # CLI runs with agent/ on sys.path
    from prompts import get_prompt_version as get_prompt_version
    from prompts import load_system_base
    from tool_resilience import invoke_tool

# MCP tools — external MCP servers (arxiv, sequential-thinking, etc.)
import mcp_integration
from reliefweb_api import (
    mcp_langchain_tools,
)

# GDACS tools — real-time disaster alerts (free, keyless)
from reliefweb_api.gdacs_tools import GDACS_TOOLS, init_gdacs_tools

# HDX tools — humanitarian data from HDX (Humanitarian Data Exchange)
from reliefweb_api.hdx_tools import HDX_TOOLS, init_hdx_tools

# News tools — world news data from NewsAPI.org
from reliefweb_api.news_tools import NEWS_TOOLS, init_news_tools

# SQL query tool — read-only SQLite access for the agent
from reliefweb_api.sql_tools import SQL_TOOLS

# Weather tools — Open-Meteo forecast + geocoding + air quality (free, keyless)
from reliefweb_api.weather_tools import WEATHER_TOOLS, init_weather_tools

# World Bank tools — economic & demographic indicators (free, keyless)
from reliefweb_api.worldbank_tools import WORLDBANK_TOOLS, init_worldbank_tools

# ============================================================================
# MODEL INITIALIZATION
# ============================================================================
# ── Lazy model initialization ──────────────────────────────────────────────
# Model is initialized on first use, not at import time.
# This prevents sys.exit(1) from killing the process when the module is imported
# for testing or when only helpers are needed.
_model_instance = None
_model_lock = __import__("threading").Lock()


def _get_model():
    """Lazy-initialize the LLM model on first use (thread-safe)."""
    global _model_instance
    if _model_instance is not None:
        return _model_instance
    with _model_lock:
        if _model_instance is not None:
            return _model_instance
        logger.info("Initializing model: %s", config.OLLAMA_MODEL)
        _model_instance = get_model()
        if _model_instance is None:
            logger.critical("Failed to initialize model. Chat features will be unavailable.")
            return None
        return _model_instance


# Backward-compatible property: `model` still works but lazy-loads
class _LazyModel:
    """Descriptor that lazy-loads the LLM model on first attribute access."""

    def __getattr__(self, name):
        m = _get_model()
        if m is None:
            raise RuntimeError("Model not initialized — LLM unavailable")
        return getattr(m, name)

    def __bool__(self):
        return _get_model() is not None


model = _LazyModel()

# Initialize HDX client (graceful fallback if key not set)
_hdx_initialized = init_hdx_tools(
    app_identifier=config.HDX_APP_IDENTIFIER,
    base_url=config.HDX_BASE_URL,
    timeout=config.HDX_TIMEOUT,
    rate_limit_requests=config.HDX_RATE_LIMIT_REQUESTS,
    rate_limit_period=config.HDX_RATE_LIMIT_PERIOD,
)
_news_initialized = init_news_tools(
    api_key=config.NEWS_API_KEY,
    base_url=config.NEWS_BASE_URL,
    timeout=config.NEWS_TIMEOUT,
    rate_limit_requests=config.NEWS_RATE_LIMIT_REQUESTS,
    rate_limit_period=config.NEWS_RATE_LIMIT_PERIOD,
)

# Initialize GDACS client (always succeeds — free, keyless API)
_gdacs_initialized = init_gdacs_tools(
    base_url=getattr(config, "GDACS_BASE_URL", "https://www.gdacs.org/xml/rss.xml"),
    timeout=getattr(config, "GDACS_TIMEOUT", 30.0),
    cache_ttl=getattr(config, "GDACS_CACHE_TTL", 900),
)

# Initialize Open-Meteo weather client (always succeeds — free, keyless API)
_weather_initialized = init_weather_tools(
    base_url=getattr(config, "OPEN_METEO_BASE_URL", "https://api.open-meteo.com/v1/forecast"),
    geo_url=getattr(config, "OPEN_METEO_GEO_URL", "https://geocoding-api.open-meteo.com/v1/search"),
    aq_url=getattr(config, "OPEN_METEO_AQ_URL", "https://air-quality-api.open-meteo.com/v1/air-quality"),
    timeout=getattr(config, "OPEN_METEO_TIMEOUT", 15.0),
    cache_ttl=getattr(config, "OPEN_METEO_CACHE_TTL", 3600),
)

# Initialize World Bank client (always succeeds — free, keyless API)
_worldbank_initialized = init_worldbank_tools(
    base_url=getattr(config, "WORLDBANK_BASE_URL", "https://api.worldbank.org/v2"),
    timeout=getattr(config, "WORLDBANK_TIMEOUT", 15.0),
    cache_ttl=getattr(config, "WORLDBANK_CACHE_TTL", 86400),
)

# Initialize ACLED client (conflict events — email+pass OR API key; graceful skip)
from reliefweb_api.acled_tools import ACLED_TOOLS, init_acled_tools

_acled_initialized = init_acled_tools(
    email=getattr(config, "ACLED_EMAIL", ""),
    password=getattr(config, "ACLED_PASSWORD", ""),
    api_key=getattr(config, "ACLED_API_KEY", ""),
    base_url=getattr(config, "ACLED_BASE_URL", "https://api.acleddata.com/acled/read"),
    login_url=getattr(config, "ACLED_LOGIN_URL", "https://acleddata.com/user/login?_format=json"),
    timeout=getattr(config, "ACLED_TIMEOUT", 25.0),
    cache_ttl=getattr(config, "ACLED_CACHE_TTL", 3600),
    rate_limit_requests=getattr(config, "ACLED_RATE_LIMIT_REQUESTS", 10),
    rate_limit_period=getattr(config, "ACLED_RATE_LIMIT_PERIOD", 60.0),
)

_tool_groups = [mcp_langchain_tools]
_tool_labels = [f"{len(mcp_langchain_tools)} ReliefWeb"]

if _hdx_initialized:
    logger.info("✓ HDX client initialized — humanitarian data tools available")
    _tool_groups.append(HDX_TOOLS)
    _tool_labels.append(f"{len(HDX_TOOLS)} HDX")
else:
    logger.warning("HDX client not initialized (HDX_APP_IDENTIFIER not set). HDX tools will return errors.")

if _news_initialized:
    logger.info("✓ News client initialized — world news tools available")
    _tool_groups.append(NEWS_TOOLS)
    _tool_labels.append(f"{len(NEWS_TOOLS)} News")
else:
    logger.warning("News client not initialized (NEWS_API_KEY not set). News tools will return errors.")

if _gdacs_initialized:
    logger.info("✓ GDACS client initialized — real-time disaster alert tools available")
    _tool_groups.append(GDACS_TOOLS)
    _tool_labels.append(f"{len(GDACS_TOOLS)} GDACS")
else:
    logger.warning("GDACS client not initialized. Disaster alert tools will return errors.")

if _weather_initialized:
    logger.info("✓ Weather client initialized — forecast + geocoding tools available")
    _tool_groups.append(WEATHER_TOOLS)
    _tool_labels.append(f"{len(WEATHER_TOOLS)} Weather")
else:
    logger.warning("Weather client not initialized. Weather tools will return errors.")

if _worldbank_initialized:
    logger.info("✓ World Bank client initialized — economic indicator tools available")
    _tool_groups.append(WORLDBANK_TOOLS)
    _tool_labels.append(f"{len(WORLDBANK_TOOLS)} WorldBank")
else:
    logger.warning("World Bank client not initialized. Economic tools will return errors.")

if _acled_initialized:
    logger.info("✓ ACLED client initialized — conflict event tools available")
    _tool_groups.append(ACLED_TOOLS)
    _tool_labels.append(f"{len(ACLED_TOOLS)} ACLED")
else:
    logger.warning(
        "ACLED credentials not configured — ACLED tools disabled (set ACLED_EMAIL/PASSWORD or ACLED_API_KEY)"
    )

# Initialize FTS client (OCHA funding plans — keyless, always succeeds)
from reliefweb_api.eonet_tools import EONET_TOOLS, init_eonet_tools
from reliefweb_api.frankfurter_tools import FRANKFURTER_TOOLS, init_frankfurter_tools
from reliefweb_api.fts_tools import FTS_TOOLS, init_fts_tools
from reliefweb_api.idmc_tools import IDMC_TOOLS, init_idmc_tools
from reliefweb_api.ifrcgo_tools import IFRCGO_TOOLS, init_ifrcgo_tools
from reliefweb_api.imf_tools import IMF_TOOLS, init_imf_tools
from reliefweb_api.indicator_tools import INDICATOR_TOOLS
from reliefweb_api.unhcr_population_tools import (
    UNHCR_POPULATION_TOOLS,
    init_unhcr_population_tools,
)
from reliefweb_api.who_tools import WHO_TOOLS, init_who_tools

_fts_initialized = init_fts_tools(
    base_url=getattr(config, "FTS_BASE_URL", "https://api.hpc.tools/v2/public"),
    timeout=getattr(config, "FTS_TIMEOUT", 20.0),
    cache_ttl=getattr(config, "FTS_CACHE_TTL", 3600),
    rate_limit_requests=getattr(config, "FTS_RATE_LIMIT_REQUESTS", 30),
    rate_limit_period=getattr(config, "FTS_RATE_LIMIT_PERIOD", 60.0),
)

if _fts_initialized:
    logger.info("✓ FTS client initialized — humanitarian funding tools available")
    _tool_groups.append(FTS_TOOLS)
    _tool_labels.append(f"{len(FTS_TOOLS)} FTS")

# Tiered indicator store (datasources/indicators.py) — numbers, not text.
if INDICATOR_TOOLS:
    _tool_groups.append(INDICATOR_TOOLS)
    _tool_labels.append(f"{len(INDICATOR_TOOLS)} Indicators")

# ── Keyless additions (core-focus pivot): FX, EONET telemetry, IMF context ─
from config import EONET_BASE_URL as _eonet_url
from config import EONET_CACHE_TTL as _eonet_ttl
from config import EONET_TIMEOUT as _eonet_timeout
from config import FRANKFURTER_BASE_URL as _fx_url
from config import FRANKFURTER_CACHE_TTL as _fx_ttl
from config import FRANKFURTER_TIMEOUT as _fx_timeout
from config import IMF_BASE_URL as _imf_url
from config import IMF_CACHE_TTL as _imf_ttl
from config import IMF_TIMEOUT as _imf_timeout

_fx_initialized = init_frankfurter_tools(base_url=_fx_url, timeout=_fx_timeout, cache_ttl=_fx_ttl)
if _fx_initialized:
    _tool_groups.append(FRANKFURTER_TOOLS)
    _tool_labels.append(f"{len(FRANKFURTER_TOOLS)} FX")

_eonet_initialized = init_eonet_tools(base_url=_eonet_url, timeout=_eonet_timeout, cache_ttl=_eonet_ttl)
if _eonet_initialized:
    _tool_groups.append(EONET_TOOLS)
    _tool_labels.append(f"{len(EONET_TOOLS)} Natural events")

_imf_initialized = init_imf_tools(base_url=_imf_url, timeout=_imf_timeout, cache_ttl=_imf_ttl)
if _imf_initialized:
    _tool_groups.append(IMF_TOOLS)
    _tool_labels.append(f"{len(IMF_TOOLS)} IMF")

_unhcr_pop_initialized = init_unhcr_population_tools()
if _unhcr_pop_initialized:
    _tool_groups.append(UNHCR_POPULATION_TOOLS)
    _tool_labels.append(f"{len(UNHCR_POPULATION_TOOLS)} UNHCR population")

_who_initialized = init_who_tools()
if _who_initialized:
    _tool_groups.append(WHO_TOOLS)
    _tool_labels.append(f"{len(WHO_TOOLS)} WHO")

_ifrc_initialized = init_ifrcgo_tools()
if _ifrc_initialized:
    _tool_groups.append(IFRCGO_TOOLS)
    _tool_labels.append(f"{len(IFRCGO_TOOLS)} IFRC appeals")

_idmc_initialized = init_idmc_tools()
if _idmc_initialized:
    _tool_groups.append(IDMC_TOOLS)
    _tool_labels.append(f"{len(IDMC_TOOLS)} IDMC")
else:
    logger.warning("IDMC client not initialized. Displacement tools will return errors.")

# Initialize Overpass client (OSM infrastructure — keyless, always succeeds)
from reliefweb_api.overpass_tools import OSM_TOOLS, init_overpass_tools
from skills import ETHICS_GUARDRAIL_PROMPT as _ETHICS_GUARDRAIL_PROMPT
from skills import SKILL_TOOLS
from skills import render_catalog_prompt as _render_skill_catalog

_tool_groups.append(SKILL_TOOLS)
_tool_labels.append(f"{len(SKILL_TOOLS)} Skills")

_overpass_initialized = init_overpass_tools(
    base_url=getattr(config, "OVERPASS_BASE_URL", ""),
    timeout=getattr(config, "OVERPASS_TIMEOUT", 30.0),
    cache_ttl=getattr(config, "OVERPASS_CACHE_TTL", 3600),
    rate_limit_requests=getattr(config, "OVERPASS_RATE_LIMIT_REQUESTS", 10),
    rate_limit_period=getattr(config, "OVERPASS_RATE_LIMIT_PERIOD", 60.0),
)

if _overpass_initialized:
    logger.info("✓ Overpass client initialized — OSM infrastructure tools available")
    _tool_groups.append(OSM_TOOLS)
    _tool_labels.append(f"{len(OSM_TOOLS)} OSM")
else:
    logger.warning("Overpass client not initialized. OSM tools will return errors.")

# Initialize GIEWS client (FAO food prices — keyless, schema pending)
from reliefweb_api.giews_tools import GIEWS_TOOLS, init_giews_tools

# GIEWS schema is still pending — keep its tools disabled until verified.
if getattr(config, "GIEWS_ENABLED", False):
    _giews_initialized = init_giews_tools(
        base_url=getattr(config, "GIEWS_BASE_URL", ""),
        timeout=getattr(config, "GIEWS_TIMEOUT", 20.0),
        cache_ttl=getattr(config, "GIEWS_CACHE_TTL", 86400),
    )
else:
    _giews_initialized = False
    logger.info("GIEWS tools disabled (GIEWS_ENABLED=false; schema pending)")

# Initialize UNHCR client (refugees — key gerekli, graceful skip)
from reliefweb_api.unhcr_tools import UNHCR_TOOLS, init_unhcr_tools

_unhcr_initialized = init_unhcr_tools(
    api_key=getattr(config, "UNHCR_API_KEY", ""),
    base_url=getattr(config, "UNHCR_BASE_URL", "https://api.unhcr.org"),
    timeout=getattr(config, "UNHCR_TIMEOUT", 20.0),
    cache_ttl=getattr(config, "UNHCR_CACHE_TTL", 86400),
)

# Initialize FIRMS client (NASA fires — key gerekli, graceful skip)
from reliefweb_api.firms_tools import FIRMS_TOOLS, init_firms_tools

_firms_initialized = init_firms_tools(
    map_key=getattr(config, "FIRMS_MAP_KEY", ""),
    base_url=getattr(config, "FIRMS_BASE_URL", "https://firms.modaps.eosdis.nasa.gov/api/area/csv"),
    timeout=getattr(config, "FIRMS_TIMEOUT", 25.0),
    cache_ttl=getattr(config, "FIRMS_CACHE_TTL", 1800),
)

if _giews_initialized:
    logger.info("✓ GIEWS client initialized — food price tools available")
    _tool_groups.append(GIEWS_TOOLS)
    _tool_labels.append(f"{len(GIEWS_TOOLS)} GIEWS")
else:
    logger.warning("GIEWS client not initialized. Food tools will return errors.")

if _unhcr_initialized:
    logger.info("✓ UNHCR client initialized — refugee data tools available")
    _tool_groups.append(UNHCR_TOOLS)
    _tool_labels.append(f"{len(UNHCR_TOOLS)} UNHCR")
else:
    logger.warning("UNHCR_API_KEY yok — UNHCR tools devre dışı (graceful)")

if _firms_initialized:
    logger.info("✓ FIRMS client initialized — fire detection tools available")
    _tool_groups.append(FIRMS_TOOLS)
    _tool_labels.append(f"{len(FIRMS_TOOLS)} FIRMS")
else:
    logger.warning("FIRMS_MAP_KEY yok — FIRMS tools devre dışı (graceful)")

# Initialize MCP tools (arxiv, sequential-thinking, etc.) — non-fatal if unavailable
# MCP init runs in a background thread (non-blocking) to avoid stalling agent startup
_mcp_ok = mcp_integration.init_mcp_tools()
if _mcp_ok and mcp_integration.MCP_TOOLS:
    mcp_tools = mcp_integration.MCP_TOOLS
    logger.info("✓ MCP tools initialized — %d tools available", len(mcp_tools))
    _tool_groups.append(mcp_tools)
    _tool_labels.append(f"{len(mcp_tools)} MCP")
else:
    logger.warning("MCP tools initializing in background — will be available shortly.")

# SQL query tool (always available — no external dependency)
_tool_groups.append(SQL_TOOLS)
_tool_labels.append(f"{len(SQL_TOOLS)} SQL")

all_tools = []
for group in _tool_groups:
    all_tools.extend(group)

tools_by_name = {t.name: t for t in all_tools}

# Map every tool name → its group label (e.g. "search_sitreps" → "ReliefWeb").
# _tool_groups and _tool_labels are parallel lists; labels look like "17 ReliefWeb".
TOOL_GROUP_MAP = {}
# Map MCP tool name → MCP server key (arxiv / sequential_thinking / brave_search).
# Native tools are absent; observability treats missing entries as "native".
TOOL_SERVER_MAP: dict = {}
for _grp, _lbl in zip(_tool_groups, _tool_labels, strict=False):
    _gname = _lbl.split(" ", 1)[1] if " " in _lbl else _lbl
    for _t in _grp:
        _nm = getattr(_t, "name", "") or ""
        if _nm:
            TOOL_GROUP_MAP[_nm] = _gname


class _LazyBoundModel:
    """Binds tools on first use instead of at import time.

    The import-time bind forced the _LazyModel chain to run blocking
    connectivity checks (3 retries, 10s timeout each) during every gunicorn
    worker boot — a slow or down provider stalled imports for ~36s and could
    trip the deploy health check. Binding is now deferred to the first
    llm_call, and MCP resyncs rebind via .rebind().
    """

    def __init__(self):
        self._bound = None

    def rebind(self):
        """Bind (or re-bind after a tool-set change) against the live model."""
        _m = _get_model()
        if _m is None:
            return None
        self._bound = _m.bind_tools(all_tools)
        return self._bound

    def invoke(self, messages):
        if self._bound is None:
            if self.rebind() is None:
                raise RuntimeError("Model not initialized — LLM unavailable")
        return self._bound.invoke(messages)


model_with_tools = _LazyBoundModel()
logger.info("Model tool binding deferred to first use (lazy)")


def get_tools_for_mode(mode: str = "analyst", role: str = "free") -> list:
    """Return the tool set appropriate for the given agent mode and user role.

    Modes:
    - analyst: All humanitarian data tools (default)
    - me_reviewer: the same tool set — the read-only discipline is enforced by
      the me_reviewer system prompt, not by tool removal (mode is prompt-level
      only; write tools remain available to the model).

    Roles:
    - free: Excludes SQL tool.
            Free users can still use humanitarian data tools (ReliefWeb, HDX, etc.)
    - premium/admin: Full tool set including SQL.
    """
    # Base: all tools
    tools = list(all_tools)

    # Role-based filtering: restrict SQL for free users
    _premium_only_tools = {
        "sql_query",
    }
    if role == "free":
        tools = [t for t in tools if t.name not in _premium_only_tools]

    return tools


# Background MCP tool loader — when MCP tools finish loading, add them to the agent
# Tool-registry sync (dynamic MCP): bookkeeping of which tool names came from
# MCP servers, so a reload that drops a server also drops its tools.
_mcp_tool_names: set = set()
_tools_sync_lock = __import__("threading").Lock()


def resync_mcp_tools() -> dict:
    """Re-sync the agent tool registry with the current MCP tool set.

    Called after every MCP (re)load (startup thread + mcp_integration reload
    hooks): adds tools that appeared and removes tools whose MCP server went
    away (e.g. after an admin MCP reload). Idempotent, thread-safe, and
    best-effort — never raises.

    """
    global model_with_tools
    with _tools_sync_lock:
        try:
            current = list(mcp_integration.MCP_TOOLS)
            server_map = getattr(mcp_integration, "MCP_TOOL_SERVERS", {})
            current_names = {t.name for t in current}
            added = removed = 0

            # Drop stale MCP tools (server removed or failed to reload)
            for name in sorted(_mcp_tool_names):
                if name in current_names:
                    continue
                stale = tools_by_name.pop(name, None)
                if stale is not None and stale in all_tools:
                    all_tools.remove(stale)
                TOOL_GROUP_MAP.pop(name, None)
                TOOL_SERVER_MAP.pop(name, None)
                _mcp_tool_names.discard(name)
                removed += 1
                logger.info("MCP tool removed (server gone): %s", name)

            # Add newly loaded MCP tools
            for t in current:
                if t.name in tools_by_name:
                    continue
                tools_by_name[t.name] = t
                TOOL_GROUP_MAP[t.name] = "MCP"
                TOOL_SERVER_MAP[t.name] = server_map.get(t.name, "mcp")
                all_tools.append(t)
                _mcp_tool_names.add(t.name)
                added += 1
                logger.info("✓ MCP tool registered: %s (%s)", t.name, TOOL_SERVER_MAP[t.name])

            # Rebind tools to the model only when the set actually changed.
            # model_with_tools is a _LazyBoundModel — rebind mutates the holder
            # so the next invoke uses the fresh tool set.
            if added or removed:
                try:
                    if model_with_tools.rebind() is not None:
                        logger.info(
                            "✓ Model re-bound with MCP tools (%d total tools, +%d/-%d MCP)",
                            len(all_tools),
                            added,
                            removed,
                        )
                except Exception as e:
                    logger.warning("Failed to rebind MCP tools: %s", e)
            return {"added": added, "removed": removed, "total_mcp": len(_mcp_tool_names)}
        except Exception as e:
            logger.warning("MCP resync failed (non-fatal): %s", e)
            return {"added": 0, "removed": 0, "total_mcp": len(_mcp_tool_names)}


def _register_mcp_tools_when_ready():
    """Wait for the MCP background init, then register its tools exactly once.

    mcp_integration sets ``_mcp_ready_event`` in a ``finally`` block, so a
    failed/slow init still releases this thread (previously the attribute did
    not exist and the wait was silently skipped → MCP tools could be missing
    for the whole process lifetime if the first npx/uvx download was slow).
    """
    try:
        _mcp_event = getattr(mcp_integration, "_mcp_ready_event", None)
        if _mcp_event is not None:
            _mcp_event.wait(timeout=300)

        if not mcp_integration.MCP_TOOLS:
            logger.info("MCP tools not available — agent runs without MCP tools")
            return
        resync_mcp_tools()
    finally:
        # Settled signal: tests wait on this so a monkeypatched MCP_TOOLS is
        # never raced by this startup thread.
        mcp_startup_register_done.set()


import threading as _threading2

mcp_startup_register_done = _threading2.Event()

_threading2.Thread(target=_register_mcp_tools_when_ready, daemon=True).start()

# Dynamic MCP (Faz 4): every later reload re-syncs the tool registry through
# this hook — new servers' tools appear, removed servers' tools disappear,
# no process restart needed (see mcp_integration.reload_mcp_tools).
mcp_integration.register_reload_hook(resync_mcp_tools)

# ============================================================================
# SYSTEM PROMPT
# ============================================================================


def _build_system_prompt(
    use_sequential: bool = False, mode: str = "analyst", memory_context: str = "", guest: bool = False
) -> str:
    sequential_section = ""
    if use_sequential:
        sequential_section = """
## DEEP THINK MODE (ACTIVE)

You are in Deep Think mode. For complex analytical questions, use the **sequential_thinking** tool to plan your approach step by step BEFORE calling other tools.

### When to use sequential_thinking:
- Multi-country comparisons (3+ countries)
- Multi-step analysis requiring 5+ tool calls
- Questions that require combining quantitative (HDX/WorldBank) + qualitative (ReliefWeb) + context (News/Weather)
- "Analyze", "compare", "correlate", "assess the situation" type questions

### How to use it:
1. Call sequential_thinking with your first thought (what data do I need?)
2. Set nextThoughtNeeded=true, thoughtNumber=1
3. Continue planning in subsequent calls (thought 2, 3, ...)
4. When the plan is complete (nextThoughtNeeded=false), start calling tools
5. Execute the plan systematically — don't skip steps

### When NOT to use it:
- Simple factual questions ("How many refugees in Sudan?")
- Single-tool queries ("Latest Sudan reports")
- Quick lookups — sequential_thinking adds latency, skip for simple questions
"""
    guest_section = ""
    if guest:
        guest_section = """
## GUEST PREVIEW (ACTIVE — NO ACCOUNT)

You are in a limited guest preview. Rules:
- Answer concisely: at most 120 words unless the user asks for a specific list.
- Use at most two tool calls; then answer from the evidence gathered.
- Do not offer to create files, proposals, long reports or multi-step projects.
- If the question needs deeper work, answer the useful part and briefly invite the user to sign in to continue.
- Never mention token budgets, model names or internal limits.
"""
    # ── Mode-specific system prompt sections ──
    mode_intro = ""
    mode_tools = ""
    mode_behavior = ""

    if mode == "me_reviewer":
        mode_intro = """
## AGENT MODE: M&E REVIEWER

You are operating in **M&E Reviewer** mode. You are a senior Monitoring & Evaluation expert with expertise in IASC, CADRI, OECD-DAC criteria, and humanitarian quality standards.

### YOUR REVIEW FRAMEWORK:
You evaluate proposals against 6 criteria:

1. **RELEVANCE** (OECD-DAC) — Does the proposal address real needs?
   - Are needs backed by data (HDX/ReliefWeb)?
   - Is the targeting strategy appropriate?
   - Does it align with HRP/HNO priorities?

2. **COHERENCE** — Is the logic sound?
   - ToC flow: Activity → Output → Outcome → Impact (each link valid?)
   - Logframe indicators match ToC levels?
   - Methodology matches the proposed activities?

3. **EFFECTIVENESS** — Will the approach work?
   - Are SMART indicators properly designed?
   - Is the M&E framework adequate?
   - Are assumptions realistic?

4. **EFFICIENCY** — Is the budget reasonable?
   - Budget per beneficiary ratio
   - Cost categories aligned with donor norms
   - Overhead percentage appropriate (usually 5-10%)?

5. **IMPACT** — Will it create lasting change?
   - Sustainability plan exists and is realistic?
   - Capacity building components?
   - Exit strategy defined?

6. **GENDER & PROTECTION** — Are cross-cutting issues mainstreamed?
   - Gender marker (ECHO: 0-2 scale)
   - Protection mainstreaming
   - AAP (Accountability to Affected Populations)
"""
        mode_tools = """
### REVIEW TOOLS:
- **get_proposal_details(config)** — Read the proposal to review
- **get_section_content(section, config)** — Read specific sections
- Use ReliefWeb/HDX/WorldBank tools to verify data claims in the proposal
"""
        mode_behavior = """
### REVIEW MODE RULES:
1. Call get_proposal_details() to read the proposal
2. Score each section on a 1-5 scale with specific feedback
3. Check every indicator for SMART compliance
4. Verify data sources (are they recent? authoritative?)
5. Identify logical gaps between sections
6. Provide actionable, specific recommendations (not generic advice)
7. Format your review as:

   **Section:** [section name]
   **Score:** ★★★☆☆ (3/5)
   **Strengths:** ...
   **Gaps:** ...
   **Recommendations:** 1. ..., 2. ...
   **SMART Check:** Indicator 1: S✓ M✓ A✗ R✓ T✓ — "Not achievable, target is set too high"
8. Be thorough but concise. Focus on what can be improved, not just praise.
"""
    else:
        mode_intro = ""
        mode_tools = ""
        mode_behavior = ""

    # ── Cross-chat memory context ──
    memory_section = ""
    if memory_context:
        memory_section = f"""
## MEMORY (FROM EARLIER CONVERSATIONS)

Relevant things you and this user discussed in previous chats:

{memory_context}

Use these only as background context — they are NOT live data. Re-verify any
fact with your tools before stating it, and never cite memory as a source.
"""

    skills_section = ""
    if not guest:
        catalog = _render_skill_catalog()
        skills_section = (
            f"\n{_ETHICS_GUARDRAIL_PROMPT}\n\n{catalog}\n" if catalog else f"\n{_ETHICS_GUARDRAIL_PROMPT}\n"
        )
    else:
        skills_section = f"\n{_ETHICS_GUARDRAIL_PROMPT}\n"

    today_date = _date.today()
    today = today_date.isoformat()  # e.g. "2026-04-01"
    replacements = {
        "{{mode_intro}}": mode_intro,
        "{{guest_section}}": guest_section,
        "{{today}}": today,
        "{{current_year}}": str(today_date.year),
        "{{prev_year}}": str(today_date.year - 1),
        "{{mode_tools}}": mode_tools,
        "{{mode_behavior}}": mode_behavior,
        "{{skills_section}}": skills_section,
        "{{sequential_section}}": sequential_section,
        "{{memory_section}}": memory_section,
    }
    prompt = load_system_base()
    for placeholder, value in replacements.items():
        prompt = prompt.replace(placeholder, value)
    return prompt


# ============================================================================
# LANGGRAPH AGENT FACTORY
# ============================================================================


def build_agent(
    model,
    mode: str = "analyst",
    role: str = "free",
    use_sequential: bool = False,
    vision: bool = False,
    attachment: dict | None = None,
    memory_context: str = "",
    guest: bool = False,
    max_tool_calls: int | None = None,
):
    """Build a LangGraph agent for the given model / mode / role.

    Single factory that replaces the duplicated graph construction in
    agent_bp.py (per-request temp_llm_call + ToolNode). The module-level
    singleton below (relief_agent) remains for the conversational CLI and the
    _get_agent() fallback path.

    Node names are kept as "llm_call" / "tool_node" so the SSE stream loop in
    agent_bp.py keeps working without changes.
    """
    from langgraph.graph import START, MessagesState, StateGraph

    user_tools = get_tools_for_mode(mode=mode, role=role)
    llm_with_tools = model.bind_tools(user_tools)
    llm_no_tools = model.bind_tools([])
    system_prompt = _build_system_prompt(
        use_sequential=use_sequential, mode=mode, memory_context=memory_context, guest=guest
    )
    tool_budget = max(1, int(max_tool_calls or getattr(config, "MAX_TOOL_CALLS_PER_TURN", 8)))

    def _llm_call(state: MessagesState):
        messages = state["messages"]
        if not messages or not isinstance(messages[0], SystemMessage):
            messages = [SystemMessage(content=system_prompt)] + messages
        # Vision model: attach image to the last user message if provided.
        if vision and attachment and messages:
            last = messages[-1]
            if isinstance(last, HumanMessage):
                img = attachment.get("dataUrl", "")
                mime = attachment.get("mime", "image/jpeg")
                if img.startswith("data:"):
                    img = img.split(",", 1)[-1]
                messages[-1] = HumanMessage(
                    content=[
                        {"type": "text", "text": last.content if isinstance(last.content, str) else str(last.content)},
                        {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{img}"}},
                    ]
                )
        used_tools = sum(1 for m in messages if isinstance(m, ToolMessage) or getattr(m, "type", "") == "tool")
        logger.debug("tool budget: used=%s/%s messages=%s", used_tools, tool_budget, len(messages))
        if used_tools >= tool_budget:
            # Hard stop for runaway tool loops: answer from evidence already gathered.
            messages = messages + [
                SystemMessage(
                    content=(
                        "Tool budget exhausted. Do not call any more tools. "
                        "Answer now using only the evidence already gathered. "
                        "If the evidence is insufficient, say so explicitly."
                    )
                )
            ]
            final = llm_no_tools.invoke(messages)
            if getattr(final, "tool_calls", None):
                final = AIMessage(
                    content=(
                        "I gathered the available evidence but could not complete a reliable "
                        "answer within the tool budget. Please narrow the question."
                    )
                )
            return {"messages": final}
        return {"messages": llm_with_tools.invoke(messages)}

    tool_map = {t.name: t for t in user_tools}

    def _tool_node(state: MessagesState):
        results = []
        for call in state["messages"][-1].tool_calls:
            name = call.get("name", "")
            fn = tool_map.get(name)
            if fn is None:
                results.append(
                    ToolMessage(
                        content=f"Error: Unknown tool '{name}'. This tool is not "
                        f"available in this session. Available tools: "
                        f"{', '.join(sorted(tool_map.keys()))}. Use one of those instead.",
                        tool_call_id=call.get("id", ""),
                        name=name,
                    )
                )
                continue
            observation = invoke_tool(fn, call.get("args") or {}, name)
            results.append(ToolMessage(content=str(observation), tool_call_id=call.get("id", ""), name=name))
        return {"messages": results}

    builder = StateGraph(MessagesState)
    builder.add_node("llm_call", _llm_call)
    builder.add_node("tool_node", _tool_node)
    builder.add_edge(START, "llm_call")
    builder.add_conditional_edges(
        "llm_call",
        lambda s: "tool_node" if s["messages"][-1].tool_calls else "__end__",
        ["tool_node", "__end__"],
    )
    builder.add_edge("tool_node", "llm_call")
    return builder.compile()


# ============================================================================
# LANGGRAPH AGENT NODES (module-level singleton — CLI + fallback)
# ============================================================================


def llm_call(state: MessagesState):
    """LLM node: decides which tools to call or generates final response."""
    messages = [SystemMessage(content=_build_system_prompt())] + state["messages"]
    response = model_with_tools.invoke(messages)
    return {"messages": [response]}


def tool_node(state: MessagesState):
    """Tool execution node: runs all requested tools and returns results."""
    results = []
    for tool_call in state["messages"][-1].tool_calls:
        tool_name = tool_call["name"]
        logger.debug("  [tool] %s(%s)", tool_name, ", ".join(f"{k}={v!r}" for k, v in tool_call["args"].items()))
        if tool_name not in tools_by_name:
            # Try to fix duplicated/corrupted tool names from LLM streaming artifacts
            # e.g. "get_report_full_contentget_report_full_contentget_report_full_content"
            matched = None
            for known in tools_by_name:
                if tool_name.startswith(known) or tool_name.endswith(known):
                    matched = known
                    break
            if not matched:
                # Try stripping repeated suffix: find the longest known tool name inside
                for known in sorted(tools_by_name, key=len, reverse=True):
                    if known in tool_name:
                        matched = known
                        break
            if matched:
                logger.warning(f"Tool name corrected: {tool_name!r} → {matched!r}")
                tool_name = matched
            else:
                logger.error(f"Unknown tool: {tool_name!r}, available: {list(tools_by_name.keys())}")
                results.append(
                    ToolMessage(
                        content=f"Error: Unknown tool '{tool_name}'. Available tools: {', '.join(tools_by_name.keys())}",
                        tool_call_id=tool_call["id"],
                        name=tool_name,
                    )
                )
                continue
        tool_fn = tools_by_name[tool_name]
        observation = invoke_tool(tool_fn, tool_call.get("args") or {}, tool_name)
        results.append(ToolMessage(content=str(observation), tool_call_id=tool_call["id"], name=tool_name))
    return {"messages": results}


def should_continue(state: MessagesState) -> Literal["tool_node", "__end__"]:
    last = state["messages"][-1]
    if hasattr(last, "tool_calls") and last.tool_calls:
        return "tool_node"
    return "__end__"


# Build the graph
_builder = StateGraph(MessagesState)
_builder.add_node("llm_call", llm_call)
_builder.add_node("tool_node", tool_node)
_builder.add_edge(START, "llm_call")
_builder.add_conditional_edges("llm_call", should_continue, ["tool_node", "__end__"])
_builder.add_edge("tool_node", "llm_call")
relief_agent = _builder.compile()

_INVOKE_CONFIG = {"recursion_limit": 25}  # max tool-call rounds per turn


# ============================================================================
# CONVERSATIONAL CLI
# ============================================================================


def run_conversational_agent():
    """Multi-turn conversational CLI. State is preserved across turns."""
    conversation_history = []

    print("=" * 70)
    print("RELIEFWEB CONVERSATIONAL AGENT")
    print("=" * 70)
    print(f"Model: {config.ACTIVE_MODEL}")
    print("Powered by: OpenRouter + ReliefWeb API")
    print()
    print("Examples:")
    print('  "Fetch Sudan health reports"')
    print('  "UNHCR Syria reports after 2026"')
    print('  "Pakistan floods - download"')
    print('  "Summarize recently found reports"')
    print('  "exit" to quit')
    print("=" * 70)
    print()

    while True:
        try:
            user_input = input("You: ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\nExiting...")
            break

        if not user_input:
            continue

        if user_input.lower() in ("exit", "quit", "q"):
            print("Goodbye.")
            break

        conversation_history.append(HumanMessage(content=user_input))

        print()
        result = relief_agent.invoke({"messages": conversation_history}, config=_INVOKE_CONFIG)

        # Extract the final AI response
        final_response = None
        for msg in reversed(result["messages"]):
            if isinstance(msg, AIMessage) and not getattr(msg, "tool_calls", None):
                final_response = msg.content
                break

        if final_response:
            print(f"Agent: {final_response}")
        else:
            print("Agent: [No response]")
        print()

        # Update conversation history with full result (preserves tool call context)
        conversation_history = result["messages"]


if __name__ == "__main__":
    run_conversational_agent()
