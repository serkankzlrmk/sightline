"""
config.py — Merged configuration for the unified ReliefWeb + SITREP application.

Merges settings from:
  - reliefwebapi/config.py     (agent, SQLite, Flask)
  - sitrep_pipeline/config.py  (pipeline, ChromaDB, LLM roles)

All values can be overridden via .env file in this directory.
"""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv

# Load .env from this directory (override=True to ensure .env values take precedence)
_ENV_PATH = Path(__file__).parent / ".env"
load_dotenv(dotenv_path=_ENV_PATH, override=True)

# Keep API keys out of logs (httpx logs request URLs; FIRMS has its key in the path).
# Installed here because every entry point imports config.
import log_redaction  # noqa: E402

log_redaction.install()

# ── .env Migration: auto-update model names ──────────────────────────────────
# This ensures production .env stays in sync with config.py defaults.
# Only updates keys that already exist in .env; does not add missing keys.
_MODEL_MIGRATIONS = {
    # gemini-2.5-* stopped routing on this OpenRouter account (ZDR guardrail
    # rejects every 2.5 endpoint), so stale .env values self-heal forward.
    "google/gemini-2.5-flash": "google/gemini-3.8-flash",
    "google/gemini-2.5-pro": "google/gemini-3.1-pro-preview",
}
_MODEL_KEYS = {
    "ACTIVE_MODEL",
    "LLM_MODEL",
    "OLLAMA_MODEL",
    "LLM_MODEL_QUESTIONS",
    "LLM_MODEL_FILTER",
    "LLM_MODEL_ANSWERS",
}


def _migrate_env_model_names():
    """Auto-migrate .env model names. Called once at import time."""
    if not _ENV_PATH.exists():
        return False
    try:
        lines = _ENV_PATH.read_text(encoding="utf-8").splitlines()
        changed = False
        for i, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("#") or "=" not in stripped:
                continue
            key, value = stripped.split("=", 1)
            key, value = key.strip(), value.strip()
            if key in _MODEL_KEYS and value in _MODEL_MIGRATIONS:
                lines[i] = f"{key}={_MODEL_MIGRATIONS[value]}"
                changed = True
        if changed:
            _ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
            # Re-load .env so the new values take effect for this process
            load_dotenv(dotenv_path=_ENV_PATH, override=True)
            logging.getLogger(__name__).info("_migrate_env_model_names: .env migrated, values reloaded")
        return changed
    except Exception as e:
        logging.getLogger(__name__).error(f"_migrate_env_model_names: Error: {e}")
        return False


_migrate_env_model_names()

# Suppress ONNX TensorRT noise early (missing nvinfer DLL on most machines)
os.environ.setdefault("ORT_LOGGING_LEVEL", "3")
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "3")
os.environ.setdefault("ORT_TENSORRT_ENGINE_CACHE_ENABLE", "0")


# ============================================================================
# PROJECT PATHS
# ============================================================================
PROJECT_ROOT = Path(__file__).parent
# Alias used by blueprints/helpers.py run_job() — must live in config, not server
BASE_DIR = PROJECT_ROOT
DOWNLOADS_DIR = Path(os.getenv("DOWNLOADS_DIR", str(PROJECT_ROOT / "reliefweb_downloads")))
DB_PATH = Path(os.getenv("DB_PATH", str(PROJECT_ROOT / "reliefweb.db")))
# Rolling corpus retention window for reliefweb.db + derived Chroma vectors (A08: 6 months).
CORPUS_RETENTION_DAYS: int = int(os.getenv("CORPUS_RETENTION_DAYS", "180"))
# A09 M3: Independently toggleable Country Map verified indicator layer.
MAP_INDICATOR_LAYER_ENABLED: bool = os.getenv("MAP_INDICATOR_LAYER_ENABLED", "true").lower() == "true"
CHATS_DB_PATH = Path(os.getenv("CHATS_DB_PATH", str(PROJECT_ROOT / "chats.db")))
INGEST_STATUS_PATH = Path(os.getenv("INGEST_STATUS_PATH", str(DB_PATH.parent / "ingest_status.json")))

# ── Observability telemetry (LLM eval & obs feature) ─────────────────────────
# A separate SQLite DB keeps analytics scans/retention pruning away from the
# chats.db write path (1 gunicorn worker, WAL, short transactions). All writes
# are best-effort: a telemetry failure must never break a chat turn.
OBS_DB_PATH = Path(os.getenv("OBS_DB_PATH", "").strip() or str(CHATS_DB_PATH.parent / "obs.db"))
# Structured indicator store (tiered, metadata-enforced numbers) — kept
# separate from the qualitative report corpus. See datasources/indicators.py.
INDICATORS_DB_PATH: Path = Path(os.getenv("INDICATORS_DB_PATH", "").strip() or str(DB_PATH.parent / "indicators.db"))
# OAuth state for the public MCP server (tokens stored hashed).
MCP_OAUTH_DB_PATH: Path = Path(os.getenv("MCP_OAUTH_DB_PATH", "").strip() or str(DB_PATH.parent / "mcp_oauth.db"))
# MCP usage accounting: quotas, burst windows, audit events (one DB, small rows).
MCP_EVENTS_DB_PATH: Path = Path(os.getenv("MCP_EVENTS_DB_PATH", "").strip() or str(DB_PATH.parent / "mcp_events.db"))
OBS_ENABLED: bool = os.getenv("OBS_ENABLED", "true").lower() == "true"
OBS_RETENTION_DAYS: int = int(os.getenv("OBS_RETENTION_DAYS", "90"))

# ── Error monitoring (separate DB so it works even when OBS_ENABLED=false) ───
ERRORS_DB_PATH = Path(os.getenv("ERRORS_DB_PATH", "").strip() or str(CHATS_DB_PATH.parent / "errors.db"))
ERRORS_ENABLED: bool = os.getenv("ERRORS_ENABLED", "true").lower() == "true"
ERRORS_RETENTION_DAYS: int = int(os.getenv("ERRORS_RETENTION_DAYS", "90"))
# Error-log uid pseudonymization salt. The public default is dev-only; in
# production without an explicit ERRORS_SALT we derive from SECRET_KEY (unique
# per deployment, not in the repo) instead of hashing with a public constant.
_ERRORS_SALT_ENV: str = os.getenv("ERRORS_SALT", "")
if _ERRORS_SALT_ENV:
    ERRORS_SALT: str = _ERRORS_SALT_ENV
elif os.getenv("SERVER_DEBUG", "").lower() == "true":
    ERRORS_SALT: str = "sightline-local-salt"
else:
    import hashlib as _hashlib
    import logging as _logging

    ERRORS_SALT: str = _hashlib.sha256(f"errors-salt:{os.getenv('SECRET_KEY', '')}".encode()).hexdigest()
    _logging.getLogger(__name__).warning(
        "ERRORS_SALT not set — derived from SECRET_KEY (uid hashes in error logs "
        "changed vs. the public default). Set ERRORS_SALT explicitly for stable attribution."
    )
RELEASE_SHA: str = os.getenv("RELEASE_SHA", "dev")

# Max concurrent agent chat streams (thread pool is 4; leave headroom for other APIs)
CHAT_MAX_CONCURRENT: int = int(os.getenv("CHAT_MAX_CONCURRENT", "8"))

# Guest chat preview: three cheap messages before sign-in.
GUEST_MESSAGE_LIMIT: int = int(os.getenv("GUEST_MESSAGE_LIMIT", "3"))
GUEST_IP_DAILY_LIMIT: int = int(os.getenv("GUEST_IP_DAILY_LIMIT", "9"))
GUEST_MODEL: str = os.getenv("GUEST_MODEL", "google/gemini-3.1-flash-lite")
GUEST_MAX_TOKENS: int = int(os.getenv("GUEST_MAX_TOKENS", "450"))
GUEST_MAX_TOOL_CALLS: int = int(os.getenv("GUEST_MAX_TOOL_CALLS", "2"))
MAX_TOOL_CALLS_PER_TURN: int = int(os.getenv("MAX_TOOL_CALLS_PER_TURN", "10"))

# Alert thresholds (scripts/alert_check.py)
ALERT_WEBHOOK_URL: str = os.getenv("ALERT_WEBHOOK_URL", "")
ALERT_TELEGRAM_BOT_TOKEN: str = os.getenv("ALERT_TELEGRAM_BOT_TOKEN", "")
ALERT_TELEGRAM_CHAT_ID: str = os.getenv("ALERT_TELEGRAM_CHAT_ID", "")
ALERT_5XX_RATE: float = float(os.getenv("ALERT_5XX_RATE", "0.02"))
ALERT_TOOL_ERROR_RATE: float = float(os.getenv("ALERT_TOOL_ERROR_RATE", "0.10"))
ALERT_MIN_REQUESTS: int = int(os.getenv("ALERT_MIN_REQUESTS", "20"))
ALERT_COOLDOWN_MIN: int = int(os.getenv("ALERT_COOLDOWN_MIN", "30"))
ALERT_DAILY_COST_USD: float = float(os.getenv("ALERT_DAILY_COST_USD", "25"))
ALERT_USER_DAILY_COST_USD: float = float(os.getenv("ALERT_USER_DAILY_COST_USD", "5"))
DATA_FRESHNESS_MAX_AGE_DAYS: int = int(os.getenv("DATA_FRESHNESS_MAX_AGE_DAYS", "3"))

# NOTE: DOWNLOADS_DIR is kept for backward compatibility but is no longer used
# by the ingest pipeline. Reports are now processed in-memory (ingest_from_api)
# and no files are written to disk. The directory is NOT auto-created anymore.

# ============================================================================
# VECTOR STORE — ChromaDB is the live vector store.
# ============================================================================
VECTOR_BACKEND: str = "chromadb"

# ============================================================================
# CHROMA DB — shared by both the agent and the SITREP pipeline
# ============================================================================
CHROMA_DIR: str = os.getenv(
    "CHROMA_DIR",
    str(PROJECT_ROOT / "reliefweb_chroma"),
)
CHROMA_COLLECTION: str = os.getenv("CHROMA_COLLECTION", "reliefweb_chunks")

# ============================================================================
EMBEDDING_DIM: int = int(os.getenv("EMBEDDING_DIM", "384"))  # all-MiniLM-L6-v2

# ============================================================================
# HDX (Humanitarian Data Exchange) — direct API client
# ============================================================================
HDX_APP_IDENTIFIER: str = os.getenv("HDX_APP_IDENTIFIER", "")
HDX_BASE_URL: str = os.getenv("HDX_BASE_URL", "https://hapi.humdata.org/api/v2")
HDX_TIMEOUT: float = float(os.getenv("HDX_TIMEOUT", "30.0"))
HDX_RATE_LIMIT_REQUESTS: int = int(os.getenv("HDX_RATE_LIMIT_REQUESTS", "60"))
HDX_RATE_LIMIT_PERIOD: float = float(os.getenv("HDX_RATE_LIMIT_PERIOD", "60.0"))

# ============================================================================
# NEWS API (NewsAPI.org) — world news data
# ============================================================================
NEWS_API_KEY: str = os.getenv("NEWS_API_KEY", "")
NEWS_BASE_URL: str = os.getenv("NEWS_BASE_URL", "https://newsapi.org/v2")
NEWS_TIMEOUT: float = float(os.getenv("NEWS_TIMEOUT", "15.0"))
NEWS_RATE_LIMIT_REQUESTS: int = int(os.getenv("NEWS_RATE_LIMIT_REQUESTS", "80"))
NEWS_RATE_LIMIT_PERIOD: float = float(os.getenv("NEWS_RATE_LIMIT_PERIOD", "86400.0"))
NEWS_CACHE_TTL: int = int(os.getenv("NEWS_CACHE_TTL", "3600"))

# ============================================================================
# GDACS — Global Disaster Alert and Coordination System (free, keyless)
# ============================================================================
GDACS_BASE_URL: str = os.getenv("GDACS_BASE_URL", "https://www.gdacs.org/xml/rss.xml")
GDACS_TIMEOUT: float = float(os.getenv("GDACS_TIMEOUT", "30.0"))
GDACS_CACHE_TTL: int = int(os.getenv("GDACS_CACHE_TTL", "900"))  # 15 min
GDACS_RATE_LIMIT_REQUESTS: int = int(os.getenv("GDACS_RATE_LIMIT_REQUESTS", "30"))
GDACS_RATE_LIMIT_PERIOD: float = float(os.getenv("GDACS_RATE_LIMIT_PERIOD", "60.0"))

# ============================================================================
# OPEN-METEO — Weather + Geocoding + Air Quality (free, keyless)
# ============================================================================
OPEN_METEO_BASE_URL: str = os.getenv("OPEN_METEO_BASE_URL", "https://api.open-meteo.com/v1/forecast")
OPEN_METEO_GEO_URL: str = os.getenv("OPEN_METEO_GEO_URL", "https://geocoding-api.open-meteo.com/v1/search")
OPEN_METEO_AQ_URL: str = os.getenv("OPEN_METEO_AQ_URL", "https://air-quality-api.open-meteo.com/v1/air-quality")
OPEN_METEO_TIMEOUT: float = float(os.getenv("OPEN_METEO_TIMEOUT", "15.0"))
OPEN_METEO_CACHE_TTL: int = int(os.getenv("OPEN_METEO_CACHE_TTL", "3600"))  # 1 hour

# ============================================================================
# ACLED — Conflict event data (battles, protests, riots, etc.)
# Auth: ACLED_EMAIL + ACLED_PASSWORD (session login) VEYA ACLED_API_KEY
# ============================================================================
ACLED_EMAIL: str = os.getenv("ACLED_EMAIL", "")
ACLED_PASSWORD: str = os.getenv("ACLED_PASSWORD", "")
ACLED_API_KEY: str = os.getenv("ACLED_API_KEY", "")
ACLED_BASE_URL: str = os.getenv("ACLED_BASE_URL", "https://acleddata.com/api/acled/read")
ACLED_LOGIN_URL: str = os.getenv("ACLED_LOGIN_URL", "https://acleddata.com/oauth/token")
ACLED_TIMEOUT: float = float(os.getenv("ACLED_TIMEOUT", "25.0"))
ACLED_CACHE_TTL: int = int(os.getenv("ACLED_CACHE_TTL", "3600"))  # 1 hour
ACLED_RATE_LIMIT_REQUESTS: int = int(os.getenv("ACLED_RATE_LIMIT_REQUESTS", "10"))
ACLED_RATE_LIMIT_PERIOD: float = float(os.getenv("ACLED_RATE_LIMIT_PERIOD", "60.0"))

# ============================================================================
# OCHA FTS — humanitarian funding plans (free; optional HTTP Basic credentials)
# Plan list: FTS_BASE_URL (v2). Per-plan funding flow: FTS_V1_BASE_URL (v1).
# ============================================================================
FTS_BASE_URL: str = os.getenv("FTS_BASE_URL", "https://api.hpc.tools/v2/public")
FTS_V1_BASE_URL: str = os.getenv("FTS_V1_BASE_URL", "https://api.hpc.tools/v1/public")
# Optional: set both or neither. Setting only one logs a warning and the client stays keyless.
FTS_CLIENT_ID: str = os.getenv("FTS_CLIENT_ID", "")
FTS_CLIENT_PASSWORD: str = os.getenv("FTS_CLIENT_PASSWORD", "")

# ── Keyless data sources added with the core-focus pivot ───────────────────
# Frankfurter (ECB reference FX) — tier_1 rate data for MPCA/procurement.
FRANKFURTER_BASE_URL: str = os.getenv("FRANKFURTER_BASE_URL", "https://api.frankfurter.dev/v1")
FRANKFURTER_TIMEOUT: float = float(os.getenv("FRANKFURTER_TIMEOUT", "20"))
FRANKFURTER_CACHE_TTL: int = int(os.getenv("FRANKFURTER_CACHE_TTL", "3600"))

# NASA EONET natural events — tier_3 telemetry (early-warning only).
EONET_BASE_URL: str = os.getenv("EONET_BASE_URL", "https://eonet.gsfc.nasa.gov/api/v3")
EONET_TIMEOUT: float = float(os.getenv("EONET_TIMEOUT", "25"))
EONET_CACHE_TTL: int = int(os.getenv("EONET_CACHE_TTL", "900"))

# IMF DataMapper macro series — tier_2 context.
IMF_BASE_URL: str = os.getenv("IMF_BASE_URL", "https://www.imf.org/external/datamapper/api/v1")
IMF_TIMEOUT: float = float(os.getenv("IMF_TIMEOUT", "30"))
IMF_CACHE_TTL: int = int(os.getenv("IMF_CACHE_TTL", "86400"))
FTS_TIMEOUT: float = float(os.getenv("FTS_TIMEOUT", "20.0"))
FTS_CACHE_TTL: int = int(os.getenv("FTS_CACHE_TTL", "3600"))  # 1 hour
FTS_RATE_LIMIT_REQUESTS: int = int(os.getenv("FTS_RATE_LIMIT_REQUESTS", "30"))
FTS_RATE_LIMIT_PERIOD: float = float(os.getenv("FTS_RATE_LIMIT_PERIOD", "60.0"))

# ============================================================================
# OPENSTREETMAP OVERPASS — Geographic infrastructure queries (free, keyless)
# ============================================================================
OVERPASS_BASE_URL: str = os.getenv("OVERPASS_BASE_URL", "")
OVERPASS_TIMEOUT: float = float(os.getenv("OVERPASS_TIMEOUT", "30.0"))
OVERPASS_CACHE_TTL: int = int(os.getenv("OVERPASS_CACHE_TTL", "3600"))  # 1 hour
OVERPASS_RATE_LIMIT_REQUESTS: int = int(os.getenv("OVERPASS_RATE_LIMIT_REQUESTS", "10"))
OVERPASS_RATE_LIMIT_PERIOD: float = float(os.getenv("OVERPASS_RATE_LIMIT_PERIOD", "60.0"))

# ============================================================================
# FAO GIEWS — Food prices + crop forecasts (keyless; schema pending)
# ============================================================================
GIEWS_ENABLED: bool = os.getenv("GIEWS_ENABLED", "false").lower() == "true"
GIEWS_BASE_URL: str = os.getenv("GIEWS_BASE_URL", "")
GIEWS_TIMEOUT: float = float(os.getenv("GIEWS_TIMEOUT", "20.0"))
GIEWS_CACHE_TTL: int = int(os.getenv("GIEWS_CACHE_TTL", "86400"))  # 24h — yıllık veri

# ============================================================================
# UNHCR — Refugee population + demographics + nowcast (Bearer key)
# ============================================================================
UNHCR_API_KEY: str = os.getenv("UNHCR_API_KEY", "")
UNHCR_BASE_URL: str = os.getenv("UNHCR_BASE_URL", "https://api.unhcr.org")
UNHCR_TIMEOUT: float = float(os.getenv("UNHCR_TIMEOUT", "20.0"))
UNHCR_CACHE_TTL: int = int(os.getenv("UNHCR_CACHE_TTL", "86400"))  # 24h — yıllık veri

# ============================================================================
# NASA FIRMS — Fire/thermal anomaly data (NASA Earthdata free MAP_KEY)
# ============================================================================
FIRMS_MAP_KEY: str = os.getenv("FIRMS_MAP_KEY", "")
FIRMS_BASE_URL: str = os.getenv("FIRMS_BASE_URL", "https://firms.modaps.eosdis.nasa.gov/api/area/csv")
FIRMS_TIMEOUT: float = float(os.getenv("FIRMS_TIMEOUT", "25.0"))
FIRMS_CACHE_TTL: int = int(os.getenv("FIRMS_CACHE_TTL", "1800"))  # 30 dk — NRT verisi

# ============================================================================
# WORLD BANK — Economic & demographic indicators (free, keyless)
# ============================================================================
WORLDBANK_BASE_URL: str = os.getenv("WORLDBANK_BASE_URL", "https://api.worldbank.org/v2")
WORLDBANK_TIMEOUT: float = float(os.getenv("WORLDBANK_TIMEOUT", "15.0"))
WORLDBANK_CACHE_TTL: int = int(os.getenv("WORLDBANK_CACHE_TTL", "86400"))  # 24 hours

# ============================================================================
# MCP (Model Context Protocol) — external tool servers
# ============================================================================
# arxiv-mcp-server: academic paper search (free, keyless — needs `uvx arxiv-mcp-server`)
MCP_ARXIV_ENABLED: bool = os.getenv("MCP_ARXIV_ENABLED", "true").lower() == "true"
# sequential-thinking: structured reasoning tool (needs Node.js + npx)
MCP_SEQUENTIAL_THINKING_ENABLED: bool = os.getenv("MCP_SEQUENTIAL_THINKING_ENABLED", "true").lower() == "true"
# brave-search: web/news/image search (needs Node.js + npx + BRAVE_API_KEY)
MCP_BRAVE_ENABLED: bool = os.getenv("MCP_BRAVE_ENABLED", "false").lower() == "true"
MCP_TAVILY_ENABLED: bool = os.getenv("MCP_TAVILY_ENABLED", "false").lower() == "true"
BRAVE_API_KEY: str = os.getenv("BRAVE_API_KEY", "")
BRAVE_DAILY_LIMIT: int = int(os.getenv("BRAVE_DAILY_LIMIT", "30"))  # max 30 Brave calls/day to protect free credit

# ============================================================================
# LLM PROVIDER
# ============================================================================
LLM_PROVIDER: str = os.getenv("LLM_PROVIDER", "openrouter")

# --- OpenRouter (default for public deployment) ---
OPENROUTER_BASE_URL: str = os.getenv("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1")
OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")

# --- Google Gemini API (OpenAI-compatible endpoint) ---
# Create a key in Google AI Studio and set it only in .env / the server env-file.
# It is sent server-side as a Bearer token and never exposed to the browser.
GOOGLE_BASE_URL: str = os.getenv("GOOGLE_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai")
GOOGLE_API_KEY: str = os.getenv("GOOGLE_API_KEY", "")
GOOGLE_TIMEOUT: int = int(os.getenv("GOOGLE_TIMEOUT", "300"))
GOOGLE_API_VERSION: str = os.getenv("GOOGLE_API_VERSION", "v1beta")
# Google AI Studio model availability changes over time; keep internal ids stable
# and map them to currently served models here (all overridable via .env).
GOOGLE_FLASH_MODEL: str = os.getenv("GOOGLE_FLASH_MODEL", "gemini-3-flash-preview")
GOOGLE_PRO_MODEL: str = os.getenv("GOOGLE_PRO_MODEL", "gemini-3.1-pro-preview")
GOOGLE_LITE_MODEL: str = os.getenv("GOOGLE_LITE_MODEL", "gemini-3.1-flash-lite")
_GOOGLE_MODEL_ALIASES = {
    "gemini-3.8-flash": GOOGLE_FLASH_MODEL,
    "gemini-3.1-pro-preview": GOOGLE_PRO_MODEL,
    "gemini-3.1-flash-lite": GOOGLE_LITE_MODEL,
    "gemma-4-31b-it": GOOGLE_FLASH_MODEL,  # Gemma is not served by AI Studio API
}

# --- Ollama (legacy, for local dev) ---
OLLAMA_BASE_URL: str = os.getenv("OLLAMA_BASE_URL", "http://localhost:11434/v1")
OLLAMA_API_KEY: str = os.getenv("OLLAMA_API_KEY", "")
OLLAMA_TIMEOUT: int = int(os.getenv("OLLAMA_TIMEOUT", "60"))


def provider_model_name(model: str, provider: str | None = None) -> str:
    """Map an internal OpenRouter-style id to the active provider's model id.

    Chat/custom model ids are stored OpenRouter-style (``google/gemini-...``)
    so switching providers does not change the UI or stored telemetry. Google's
    OpenAI-compatible endpoint expects the bare Gemini model id.
    """
    provider = (provider or LLM_PROVIDER or "").lower()
    if provider == "google":
        bare = str(model)[len("google/") :] if str(model).startswith("google/") else str(model)
        return _GOOGLE_MODEL_ALIASES.get(bare, bare)
    return str(model)


def model_available_for_provider(model: str, provider: str | None = None) -> bool:
    """Whether a model id can be served by the active provider."""
    provider = (provider or LLM_PROVIDER or "").lower()
    if provider == "google":
        return str(model).startswith("google/")
    return True


# --- Effective LLM settings (resolved based on LLM_PROVIDER) ---
if LLM_PROVIDER == "openrouter":
    _LLM_BASE_URL: str = OPENROUTER_BASE_URL
    _LLM_API_KEY: str = OPENROUTER_API_KEY
    _LLM_TIMEOUT: int = OLLAMA_TIMEOUT
elif LLM_PROVIDER == "google":
    _LLM_BASE_URL: str = GOOGLE_BASE_URL
    _LLM_API_KEY: str = GOOGLE_API_KEY
    _LLM_TIMEOUT: int = GOOGLE_TIMEOUT
else:
    _LLM_BASE_URL: str = OLLAMA_BASE_URL
    _LLM_API_KEY: str = OLLAMA_API_KEY
    _LLM_TIMEOUT: int = OLLAMA_TIMEOUT

# ============================================================================
# ACTIVE MODEL
# ============================================================================
ACTIVE_MODEL: str = os.getenv("ACTIVE_MODEL", "google/gemma-4-31b-it")

# reliefwebapi agent uses OLLAMA_MODEL (also aliased to ACTIVE_MODEL)
OLLAMA_MODEL: str = os.getenv("OLLAMA_MODEL", ACTIVE_MODEL)

# sitrep_pipeline uses LLM_MODEL
LLM_MODEL: str = os.getenv("LLM_MODEL", ACTIVE_MODEL)

# ============================================================================
# CHAT MODEL SELECTOR — available models for agent chat
# ============================================================================
CHAT_MODELS: dict = {
    "flash": {
        "name": "Flash",
        "model": "google/gemini-3.8-flash",
        "desc": "Fast responses",
        "premium": False,
    },
    "deep_think": {
        "name": "Deep Think",
        "model": "google/gemini-3.1-pro-preview",
        "desc": "Deep analysis with sequential reasoning",
        "premium": True,
        "sequential": True,
    },
    "vision": {
        "name": "Vision",
        "model": "google/gemini-3.8-flash",
        "desc": "Image + document analysis (PDF/DOC/Image)",
        "premium": True,
        "vision": True,
    },
}

# Extra OpenRouter models selectable via the "Select" option — premium/admin only.
# Chosen for strong quality at a reasonable price (verified live against
# OpenRouter's /models endpoint; prices are per 1M tokens).
# "gemma-free" is OpenRouter's zero-cost :free variant of the server default
# model — usable with an empty credit balance (OpenRouter free tier, ~50
# requests/day per account); premium=False so anyone can pick it.
CUSTOM_MODELS: dict = {
    "gemma-free": {
        "name": "Gemma 4 31B (Free)",
        "model": "google/gemma-4-31b-it:free",
        "desc": "Free tier · $0 · needs standard OpenRouter data policy",
        "premium": False,
    },
    "deepseek-v3": {
        "name": "DeepSeek V3",
        "model": "deepseek/deepseek-chat",
        "desc": "Strong generalist · cheap",
        "premium": True,
    },
    "gpt-5.1": {"name": "GPT-5.1", "model": "openai/gpt-5.1", "desc": "Reasoning", "premium": True},
    "glm-4.6": {"name": "GLM-4.6", "model": "z-ai/glm-4.6", "desc": "Strong generalist", "premium": True},
    "gemini-3.8": {
        "name": "Gemini 3.8 Flash",
        "model": "google/gemini-3.8-flash",
        "desc": "Fast + multimodal",
        "premium": True,
    },
    "gpt-4o-mini": {"name": "GPT-4o mini", "model": "openai/gpt-4o-mini", "desc": "Cheap generalist", "premium": True},
    "claude-sonnet-4.5": {
        "name": "Claude Sonnet 4.5",
        "model": "anthropic/claude-sonnet-4.5",
        "desc": "High quality · pricier",
        "premium": True,
    },
    "gpt-4o": {"name": "GPT-4o", "model": "openai/gpt-4o", "desc": "High quality", "premium": True},
}

# ============================================================================
# MODEL PARAMETERS — reliefwebapi agent
# ============================================================================
MODEL_TEMPERATURE: float = float(os.getenv("MODEL_TEMPERATURE", "0.3"))
MODEL_MAX_TOKENS: int = int(os.getenv("MODEL_MAX_TOKENS", "2048"))

# ============================================================================
# ROLE-BASED LLM SETTINGS — sitrep pipeline stages
# ============================================================================
LLM_TEMPERATURE: float = 0.0
# Reasoning models (e.g. gemini-3-flash-preview) spend much of a small
# completion budget thinking before emitting content; 1024 truncated
# generic synthesis calls on prod. 2048 keeps headroom — EOS bounds output.
LLM_MAX_TOKENS_DEFAULT: int = int(os.getenv("LLM_MAX_TOKENS_DEFAULT", "2048"))
LLM_MAX_TOKENS_ANSWER: int = 4096
LLM_MAX_TOKENS_SUMMARY: int = 4096
# Reasoning models (gemini-3-flash-preview) spend most of a small completion
# budget thinking before emitting content — headline budgets need headroom.
LLM_MAX_TOKENS_HEADLINE: int = 300
LLM_TIMEOUT: int = int(os.getenv("LLM_TIMEOUT", "180"))
LLM_MAX_RETRIES: int = int(os.getenv("LLM_MAX_RETRIES", "3"))

# SITREP pipeline subprocess timeout (seconds). A stuck pipeline (ChromaDB lock,
# LLM stall) is killed after this deadline to free the worker thread.
SITREP_JOB_TIMEOUT: int = int(os.getenv("SITREP_JOB_TIMEOUT", "1800"))  # 30 min

# Question generation
LLM_MODEL_QUESTIONS: str = os.getenv("LLM_MODEL_QUESTIONS", LLM_MODEL)
LLM_TEMPERATURE_QUESTIONS: float = float(os.getenv("LLM_TEMPERATURE_QUESTIONS", "0.7"))

# Question filtering
LLM_MODEL_FILTER: str = os.getenv("LLM_MODEL_FILTER", LLM_MODEL)
LLM_TEMPERATURE_FILTER: float = float(os.getenv("LLM_TEMPERATURE_FILTER", "0.0"))

# RAG answers / summaries
LLM_MODEL_ANSWERS: str = os.getenv("LLM_MODEL_ANSWERS", LLM_MODEL)
LLM_TEMPERATURE_ANSWERS: float = float(os.getenv("LLM_TEMPERATURE_ANSWERS", "0.0"))

# ============================================================================
# RETRIEVAL PARAMETERS — sitrep pipeline
# ============================================================================
RETRIEVAL_TOP_K: int = int(os.getenv("RETRIEVAL_TOP_K", "10"))
RETRIEVAL_TOP_K_SUMMARY: int = int(os.getenv("RETRIEVAL_TOP_K_SUMMARY", "20"))
RRF_K: int = int(os.getenv("RRF_K", "60"))
RRF_NUM_SUBQUERIES: int = int(os.getenv("RRF_NUM_SUBQUERIES", "3"))

# ============================================================================
# CLUSTERING PARAMETERS — sitrep pipeline
# ============================================================================
UMAP_N_COMPONENTS: int = 10
UMAP_METRIC: str = "cosine"
UMAP_MIN_DIST: float = 0.0

HDBSCAN_METRIC: str = "euclidean"
HDBSCAN_CLUSTER_SELECTION_METHOD: str = "eom"

HP_N_NEIGHBORS_RANGE: tuple = (5, 30)
HP_MIN_CLUSTER_SIZE_RANGE: tuple = (10, 100)
HP_MIN_SAMPLES_RANGE: tuple = (1, 10)
HP_EPSILON_OPTIONS: tuple = (0.0, 0.05, 0.1, 0.2, 0.3)
HP_SEARCH_ITERATIONS: int = int(os.getenv("HP_SEARCH_ITERATIONS", "30"))
HP_MIN_CLUSTERS: int = int(os.getenv("HP_MIN_CLUSTERS", "4"))

# ============================================================================
# QUESTION GENERATION PARAMETERS
# ============================================================================
QUESTION_RUNS_PER_CLUSTER: int = int(os.getenv("QUESTION_RUNS_PER_CLUSTER", "2"))
QUESTION_DEDUP_THRESHOLD: float = float(os.getenv("QUESTION_DEDUP_THRESHOLD", "0.7"))
MAX_QUESTIONS_PER_CLUSTER: int = int(os.getenv("MAX_QUESTIONS_PER_CLUSTER", "4"))
MAX_TOTAL_QUESTIONS: int = int(os.getenv("MAX_TOTAL_QUESTIONS", "120"))
# Note: MAX_CLUSTERS removed — HDBSCAN determines cluster count naturally.
# MAX_TOTAL_QUESTIONS distributes budget proportionally across all clusters,
# so more clusters = fewer questions per cluster, but all topics are preserved.

# Weekly bulletin — cap number of countries fetched to avoid OOM on 4GB VMs.
# With ~80 countries × 500 chunks each = 40k chunk dicts in memory, the bulletin
# generator can exhaust memory. This cap limits the worst case.
BULLETIN_MAX_COUNTRIES: int = int(os.getenv("BULLETIN_MAX_COUNTRIES", "30"))
BULLETIN_CHUNK_LIMIT: int = int(os.getenv("BULLETIN_CHUNK_LIMIT", "200"))

# ============================================================================
# OUTPUT DIRECTORIES — sitrep pipeline
# ============================================================================
_BASE = PROJECT_ROOT / "output"
OUTPUT_DIR = _BASE
OUTPUT_CLUSTERS_DIR = _BASE / "clusters"
OUTPUT_QUESTIONS_DIR = _BASE / "questions"
OUTPUT_ANSWERS_DIR = _BASE / "answers"
OUTPUT_SUMMARIES_DIR = _BASE / "summaries"
OUTPUT_REPORTS_DIR = _BASE / "reports"
OUTPUT_BULLETINS_DIR = _BASE / "bulletins"

for _d in [
    OUTPUT_DIR,
    OUTPUT_CLUSTERS_DIR,
    OUTPUT_QUESTIONS_DIR,
    OUTPUT_ANSWERS_DIR,
    OUTPUT_SUMMARIES_DIR,
    OUTPUT_REPORTS_DIR,
    OUTPUT_BULLETINS_DIR,
]:
    _d.mkdir(parents=True, exist_ok=True)

# ============================================================================
# RELIEFWEB API
# ============================================================================
RELIEFWEB_APPNAME: str = os.getenv("RELIEFWEB_APPNAME", "sightline_platform")

# ============================================================================
# FLASK / SERVER
# ============================================================================
SERVER_HOST: str = os.getenv("SERVER_HOST", "0.0.0.0")
SERVER_PORT: int = int(os.getenv("SERVER_PORT", "5001"))
SERVER_DEBUG: bool = os.getenv("SERVER_DEBUG", "false").lower() == "true"
SERVER_API_KEY: str = os.getenv("SERVER_API_KEY", "")
CORS_ORIGINS: str = os.getenv("CORS_ORIGINS", "*")

# Canonical public origin — used for SEO canonical tags and sitemap URLs.
SITE_URL: str = os.getenv("SITE_URL", "https://sightlinehumanitarian.com").rstrip("/")

# Google Analytics 4 measurement ID (gtag.js head tag). Empty = analytics off
# (local/dev). Set in production, e.g. G-XXXXXXXXXX.
GOOGLE_ANALYTICS_ID: str = os.getenv("GOOGLE_ANALYTICS_ID", "").strip()


# Google AdSense publisher ID (e.g. "ca-pub-1234567890"). Empty = no ad code
# rendered anywhere. Ads are only served on public SSR pages (crisis, bulletin,
# sitrep, country) — never inside the SPA — and hidden for signed-in users.


# CARTO basemap API key (free tier: 5M tile requests/month, https://carto.com/basemaps/apikey/).
# CARTO raster basemaps require a key since Aug 2026 — keyless requests return a
# watermark tile instead of real map imagery. Empty = crisis map uses OpenStreetMap
# tiles directly (keyless), which are the default fallback provider anyway.
CARTO_API_KEY: str = os.getenv("CARTO_API_KEY", "").strip()

# Per-IP cap for the SEO HTML routes (not /api/* — those have their own limiter).
# Googlebot and known crawlers are exempt via user-agent allowlist.
SEO_RATE_LIMIT_PER_MIN: int = int(os.getenv("SEO_RATE_LIMIT_PER_MIN", "300"))
# ── Personal-data retention (enforced daily by observability/privacy_retention.py;
# the periods are disclosed on /privacy, keep both in sync) ──────────────────
EVENTS_RETENTION_DAYS: int = int(os.getenv("EVENTS_RETENTION_DAYS", "90"))
AUDIT_EVENTS_RETENTION_DAYS: int = int(os.getenv("AUDIT_EVENTS_RETENTION_DAYS", "365"))
GUEST_USAGE_RETENTION_DAYS: int = int(os.getenv("GUEST_USAGE_RETENTION_DAYS", "90"))
GUEST_CHAT_RETENTION_DAYS: int = int(os.getenv("GUEST_CHAT_RETENTION_DAYS", "30"))
MCP_EVENTS_RETENTION_DAYS: int = int(os.getenv("MCP_EVENTS_RETENTION_DAYS", "90"))
LEADS_RETENTION_DAYS: int = int(os.getenv("LEADS_RETENTION_DAYS", "730"))
SEO_RATE_WINDOW_SECONDS: int = int(os.getenv("SEO_RATE_WINDOW_SECONDS", "60"))

# Optional off-server backup storage. Live reads and writes never use R2.
R2_BACKUP_ENABLED: bool = os.getenv("R2_BACKUP_ENABLED", "false").lower() == "true"
R2_ACCOUNT_ID: str = os.getenv("R2_ACCOUNT_ID", "")
R2_ACCESS_KEY_ID: str = os.getenv("R2_ACCESS_KEY_ID", "")
R2_SECRET_ACCESS_KEY: str = os.getenv("R2_SECRET_ACCESS_KEY", "")
R2_BUCKET: str = os.getenv("R2_BUCKET", "")
R2_ENDPOINT_URL: str = os.getenv("R2_ENDPOINT_URL", "")
R2_BACKUP_PREFIX: str = os.getenv("R2_BACKUP_PREFIX", "sightline-backups")
R2_BACKUP_RETENTION_DAYS: int = int(os.getenv("R2_BACKUP_RETENTION_DAYS", "30"))
# Source-PDF archive to R2 is controlled separately from the backup flag.
SOURCE_PDF_ARCHIVE_ENABLED: bool = os.getenv("SOURCE_PDF_ARCHIVE_ENABLED", "false").lower() == "true"

# DESKTOP_MODE: bypass Firebase auth for local desktop use (loopback only).
# When true, all requests get a mock admin user — no Firebase SA file needed.
# Combine with SERVER_HOST=127.0.0.1 for safety.
DESKTOP_MODE: bool = os.getenv("DESKTOP_MODE", "false").lower() == "true"

# Public contact email shown in the frontend (rate-limit messages, etc.)
CONTACT_EMAIL: str = os.getenv("CONTACT_EMAIL", "support@sightlinehumanitarian.com")

# Connect page: marketplace listing state per assistant ("none" | "review" | "live")
CONNECT_CHATGPT_LISTING: str = os.getenv("CONNECT_CHATGPT_LISTING", "review").strip().lower()
CONNECT_CHATGPT_LISTING_URL: str = os.getenv("CONNECT_CHATGPT_LISTING_URL", "").strip()
CONNECT_CLAUDE_LISTING: str = os.getenv("CONNECT_CLAUDE_LISTING", "live").strip().lower()
CONNECT_CLAUDE_LISTING_URL: str = os.getenv(
    "CONNECT_CLAUDE_LISTING_URL", "https://claude.ai/directory/sightline-humanitarian"
).strip()

# Firebase service account JSON path (env-driven, falls back to well-known locations)
FIREBASE_SERVICE_ACCOUNT_PATH: str = os.getenv("FIREBASE_SERVICE_ACCOUNT_PATH", "")

# Google Search Console performance snapshots (read-only service account).
GSC_ENABLED: bool = os.getenv("GSC_ENABLED", "false").lower() == "true"
GSC_SITE_URL: str = os.getenv("GSC_SITE_URL", f"{SITE_URL.rstrip('/')}/")
GSC_CREDENTIALS_PATH: str = os.getenv("GSC_CREDENTIALS_PATH", "").strip() or FIREBASE_SERVICE_ACCOUNT_PATH
GSC_DB_PATH = Path(os.getenv("GSC_DB_PATH", "").strip() or str(DB_PATH.parent / "growth.db"))

# Newsletter (Brevo). Secrets stay in the server environment only.
BREVO_API_KEY: str = os.getenv("BREVO_API_KEY", "").strip()
NEWSLETTER_FROM_EMAIL: str = os.getenv("NEWSLETTER_FROM_EMAIL", "signal@sightlinehumanitarian.com").strip()
NEWSLETTER_FROM_NAME: str = os.getenv("NEWSLETTER_FROM_NAME", "Sightline").strip()
NEWSLETTER_REPLY_TO: str = os.getenv("NEWSLETTER_REPLY_TO", NEWSLETTER_FROM_EMAIL).strip()
BREVO_LIST_ID: int = int(os.getenv("BREVO_LIST_ID", "0") or "0")
GSC_LOOKBACK_DAYS: int = int(os.getenv("GSC_LOOKBACK_DAYS", "28"))
GSC_DATA_LAG_DAYS: int = int(os.getenv("GSC_DATA_LAG_DAYS", "3"))
GSC_ROW_LIMIT: int = int(os.getenv("GSC_ROW_LIMIT", "1000"))

# IndexNow (Bing/Seznam instant submission). The fixed default key must be
# mirrored by a root-level route serving the raw key text for verification.
INDEXNOW_KEY: str = os.getenv("INDEXNOW_KEY", "a8df1d0078e145e29381e74bdf3b4adf").strip()

# In production (SERVER_DEBUG=false), reject wildcard CORS for safety.
# Wildcard CORS allows any website to make authenticated API calls if it
# can obtain a token (e.g., via XSS). Dev mode keeps `*` for convenience.
if not SERVER_DEBUG and CORS_ORIGINS.strip() == "*":
    import logging as _cfg_logging

    _cfg_logging.getLogger(__name__).warning(
        "CORS_ORIGINS=* in production (SERVER_DEBUG=false) is insecure. "
        "Set CORS_ORIGINS to your production domain. Falling back to same-origin."
    )
    CORS_ORIGINS = ""

# SSL verification for outbound HTTP requests (ReliefWeb API, PDF downloads)
SSL_VERIFY: bool = os.getenv("SSL_VERIFY", "true").lower() == "true"
SSL_CA_BUNDLE: str = os.getenv("SSL_CA_BUNDLE", "")
if not SSL_VERIFY and not SERVER_DEBUG:
    import logging as _ssl_log
    import sys

    _ssl_log.getLogger(__name__).error(
        "SSL_VERIFY=false in production (SERVER_DEBUG=false) — all outbound "
        "HTTPS calls (ReliefWeb, HDX, Supabase) are vulnerable to MITM. "
        "Set SSL_VERIFY=true or configure SSL_CA_BUNDLE for corporate proxies."
    )
    print(
        "FATAL: SSL_VERIFY=false in production. Set SSL_VERIFY=true in your .env file.",
        file=sys.stderr,
    )
    sys.exit(1)
SECRET_KEY: str = os.getenv("SECRET_KEY", "")
if not SECRET_KEY:
    if os.getenv("SERVER_DEBUG", "").lower() == "true":
        # Generate a random ephemeral key for dev — never use a hardcoded string
        # (hardcoded keys allow session forgery if the repo is public).
        import secrets as _secrets

        SECRET_KEY = _secrets.token_hex(32)
        import warnings

        warnings.warn(
            "SECRET_KEY not set — generated random ephemeral dev key. Set SECRET_KEY in .env for production!",
            stacklevel=2,
        )
    else:
        # Production without SECRET_KEY — fail fast. A missing SECRET_KEY means
        # sessions reset on every restart, which is an operational hazard.
        import sys

        print(
            "FATAL: SECRET_KEY is not set in production. Set SECRET_KEY in your .env file and restart.",
            file=sys.stderr,
        )
        sys.exit(1)

# Aliases for reliefwebapi compatibility
FLASK_PORT = SERVER_PORT
FLASK_DEBUG = SERVER_DEBUG
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

# ============================================================================
# RATE LIMITING — daily message limit per user (role-aware)
# Owner-approved defaults (2026-11-28): free 20/day, premium 100/day.
# ============================================================================
DAILY_MESSAGE_LIMIT: int = int(os.getenv("DAILY_MESSAGE_LIMIT", "20"))
PREMIUM_MESSAGE_LIMIT: int = int(os.getenv("PREMIUM_MESSAGE_LIMIT", "100"))
ADMIN_MESSAGE_LIMIT: int = 999  # effectively unlimited


# ============================================================================
# COMPATIBILITY — expose a config object for reliefwebapi's `from config import config`
# ============================================================================
class _Config:
    """Thin object wrapper so `from config import config; config.FLASK_PORT` works."""

    def __getattr__(self, name):
        try:
            return globals()[name]
        except KeyError:
            raise AttributeError(f"Config has no attribute '{name}'")


config = _Config()
