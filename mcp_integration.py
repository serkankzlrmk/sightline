"""
mcp_integration.py — MCP (Model Context Protocol) server integration for Sightline.

Connects to external MCP servers (arxiv, sequential-thinking, etc.) via stdio
transport, loads their tools as LangChain BaseTool objects, and wraps them in
sync callables so the existing sync agent (relief_agent.py) can use them without
an async refactor.

Pattern:
1. At startup, create a MultiServerMCPClient (async) and load tools.
2. Wrap each async MCP tool in a sync LangChain @tool function.
3. Add wrapped tools to all_tools in relief_agent.py.

Usage in relief_agent.py:
    from mcp_integration import init_mcp_tools, MCP_TOOLS
    init_mcp_tools()  # called at startup
    # MCP_TOOLS is a list of LangChain BaseTool objects (sync)
"""

import asyncio
import logging
import os
import shutil
import threading
import time
from datetime import date
from pathlib import Path

logger = logging.getLogger(__name__)

# MCP tools loaded at startup (sync-wrapped LangChain BaseTool list)
MCP_TOOLS: list = []
# tool name → MCP server key (arxiv / sequential_thinking / brave_search / tavily).
# Kept separate from the "MCP" tool group so observability can attribute usage
# per server instead of lumping every MCP tool together.
MCP_TOOL_SERVERS: dict = {}
_RAW_TOOL_SERVERS: dict = {}
# Set once the background loader has finished (success OR failure). The agent
# registration thread waits on this instead of blindly polling; before this
# existed, a slow first-time npx/uvx download (>30s) could leave the agent
# running without any MCP tools until the process restarted.
_mcp_ready_event = threading.Event()
MCP_READY_AT: float | None = None
_mcp_initialized = False
_mcp_lock = threading.Lock()

# Hooks fired after every MCP (re)load completes — the agent registers one to
# re-sync its tool registry (dynamic MCP: servers come and go without a process
# restart; see reload_mcp_tools / docs/BYOK_ROADMAP_TR.md Faz 4).
_RELOAD_HOOKS: list = []


def register_reload_hook(fn) -> None:
    """Register a no-arg callable invoked after each MCP (re)load completes.

    Hook failures are logged and swallowed — registration is best-effort.
    """
    if callable(fn) and fn not in _RELOAD_HOOKS:
        _RELOAD_HOOKS.append(fn)


def _fire_reload_hooks() -> None:
    for fn in list(_RELOAD_HOOKS):
        try:
            fn()
        except Exception as e:  # noqa: BLE001 — one broken hook must not break others
            logger.warning("MCP reload hook %r failed: %s", getattr(fn, "__name__", fn), e)


# Brave Search daily rate limiting (protect the $5/month free credit)
_BRAVE_DAILY_LIMIT = int(os.getenv("BRAVE_DAILY_LIMIT", "30"))  # max 30 Brave calls/day
_brave_call_count = {"date": "", "count": 0}
_brave_lock = threading.Lock()


def _check_brave_rate_limit() -> tuple:
    """Check if Brave Search daily limit is reached. Returns (allowed, remaining)."""
    today = date.today().isoformat()
    with _brave_lock:
        if _brave_call_count["date"] != today:
            _brave_call_count["date"] = today
            _brave_call_count["count"] = 0
        if _brave_call_count["count"] >= _BRAVE_DAILY_LIMIT:
            return False, 0
        _brave_call_count["count"] += 1
        remaining = _BRAVE_DAILY_LIMIT - _brave_call_count["count"]
        return True, remaining


# MCP server configurations — populated from config/env at init time
_MCP_SERVERS = {}


def _load_custom_servers() -> dict:
    """Custom MCP servers from MCP_SERVERS_JSON (inline JSON or a file path).

    Adding a server becomes a configuration change instead of a code change:
    {"myserver": {"command": "npx", "args": ["-y", "my-mcp"],
                  "env": {"MY_KEY": "..."}, "transport": "stdio"}}

    Invalid entries are skipped with a warning — one bad server never
    blocks the rest.
    """
    import json
    import os

    raw = os.getenv("MCP_SERVERS_JSON", "").strip()
    if not raw:
        return {}
    if os.path.isfile(raw):
        try:
            with open(raw, encoding="utf-8") as fh:
                raw = fh.read()
        except OSError as e:
            logger.warning("MCP: MCP_SERVERS_JSON file unreadable: %s", e)
            return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.warning("MCP: MCP_SERVERS_JSON is not valid JSON (%s) — ignoring", e)
        return {}
    if not isinstance(data, dict):
        logger.warning("MCP: MCP_SERVERS_JSON must be an object of servers — ignoring")
        return {}

    servers = {}
    for key, conf in data.items():
        if not isinstance(conf, dict):
            logger.warning("MCP: custom server '%s' invalid (not an object) — skipping", key)
            continue
        # Remote MCP endpoints (streamable HTTP / SSE) need a url, not a command.
        url = str(conf.get("url") or "").strip()
        if url:
            servers[str(key)] = {
                "url": url,
                "transport": str(conf.get("transport") or "streamable_http"),
            }
            continue
        if not str(conf.get("command") or "").strip():
            logger.warning("MCP: custom server '%s' invalid (needs 'command' or 'url') — skipping", key)
            continue
        servers[str(key)] = {
            "command": str(conf["command"]),
            "args": [str(a) for a in conf.get("args", []) or []],
            "env": {str(k): str(v) for k, v in (conf.get("env") or {}).items()},
            "transport": str(conf.get("transport", "stdio")),
        }
    if servers:
        logger.info("MCP: %d custom server(s) from MCP_SERVERS_JSON: %s", len(servers), list(servers))
    return servers


def _resolve_arxiv_launch() -> tuple:
    """Resolve how to launch the arxiv MCP server. Returns (command, args).

    Order: MCP_ARXIV_COMMAND override → uvx on PATH → project-venv uvx →
    arxiv-mcp-server console script (PATH or project venv). Local dev
    machines often lack uv, so the venv fallback keeps arXiv tools working
    outside Docker (pip install arxiv-mcp-server). Returns ("", []) when
    nothing is available.
    """
    override = os.getenv("MCP_ARXIV_COMMAND", "").strip()
    if override:
        args = [a for a in os.getenv("MCP_ARXIV_ARGS", "").split() if a]
        return override, args

    if shutil.which("uvx"):
        return "uvx", ["--no-cache", "arxiv-mcp-server"]

    venv_bin = Path(__file__).resolve().parent / ".venv" / "bin"
    venv_uvx = venv_bin / "uvx"
    if venv_uvx.is_file():
        return str(venv_uvx), ["--no-cache", "arxiv-mcp-server"]

    console = shutil.which("arxiv-mcp-server") or ""
    if not console and (venv_bin / "arxiv-mcp-server").is_file():
        console = str(venv_bin / "arxiv-mcp-server")
    if console:
        return console, []

    logger.warning(
        "MCP: no uvx or arxiv-mcp-server found — arxiv server unavailable "
        "(install uv, or `pip install arxiv-mcp-server` into the project venv)"
    )
    return "", []


def _configure_servers():
    """Build MCP server config dict from environment variables."""
    import os

    # Set cache dirs to /tmp BEFORE any subprocess starts
    # (systemd ProtectSystem=strict makes /opt read-only)
    os.environ["UV_CACHE_DIR"] = "/tmp/uv-cache"
    os.environ["npm_config_cache"] = "/tmp/npm-cache"
    os.makedirs("/tmp/uv-cache", exist_ok=True)
    os.makedirs("/tmp/npm-cache", exist_ok=True)

    servers = {}

    # arxiv-mcp-server (free, keyless — always add if a launcher is available)
    arxiv_enabled = os.getenv("MCP_ARXIV_ENABLED", "true").lower() == "true"
    if arxiv_enabled:
        arxiv_cmd, arxiv_args = _resolve_arxiv_launch()
        if arxiv_cmd:
            servers["arxiv"] = {
                "command": arxiv_cmd,
                "args": arxiv_args,
                "env": {
                    "XDG_CACHE_HOME": "/tmp",
                    "HOME": "/tmp",
                },
                "transport": "stdio",
            }

    # sequential-thinking (needs Node.js — only add if enabled)
    seq_enabled = os.getenv("MCP_SEQUENTIAL_THINKING_ENABLED", "true").lower() == "true"
    if seq_enabled:
        servers["sequential_thinking"] = {
            "command": "npx",
            "args": ["-y", "@modelcontextprotocol/server-sequential-thinking"],
            "env": {
                "npm_config_cache": "/tmp/npm-cache",
                "HOME": "/tmp",
            },
            "transport": "stdio",
        }

    # brave-search (needs Node.js + BRAVE_API_KEY — only add if enabled + key present)
    brave_enabled = os.getenv("MCP_BRAVE_ENABLED", "false").lower() == "true"
    brave_key = os.getenv("BRAVE_API_KEY", "")
    if brave_enabled and brave_key:
        servers["brave_search"] = {
            "command": "npx",
            "args": ["-y", "@brave/brave-search-mcp-server"],
            "env": {
                "BRAVE_API_KEY": brave_key,
                "npm_config_cache": "/tmp/npm-cache",
                "HOME": "/tmp",
            },
            "transport": "stdio",
        }
        logger.info("MCP: Brave Search enabled (API key present)")
    elif brave_enabled and not brave_key:
        logger.warning("MCP: Brave Search enabled but BRAVE_API_KEY not set — skipping")

    # tavily-mcp (AI-optimized web search — key present only; Brave yanına)
    tavily_enabled = os.getenv("MCP_TAVILY_ENABLED", "false").lower() == "true"
    tavily_key = os.getenv("TAVILY_API_KEY", "")
    if tavily_enabled and tavily_key:
        servers["tavily"] = {
            "command": "npx",
            "args": ["-y", "tavily-mcp"],
            "env": {
                "TAVILY_API_KEY": tavily_key,
                "npm_config_cache": "/tmp/npm-cache",
                "HOME": "/tmp",
            },
            "transport": "stdio",
        }
        logger.info("MCP: Tavily enabled (API key present)")
    elif tavily_enabled and not tavily_key:
        logger.warning("MCP: Tavily enabled but TAVILY_API_KEY not set — skipping")

    # ── Built-in remote (keyless) MCP endpoints — core data sources ──────
    # These are official/community MCP servers reachable over streamable HTTP.
    # Defaults keep chat prompts lean via per-server tool allowlists below.
    if os.getenv("MCP_IOM_DTM_ENABLED", "true").lower() == "true":
        servers["iom_dtm"] = {
            "url": os.getenv("MCP_IOM_DTM_URL", "https://dtmdata.iom.int/mcp"),
            "transport": "streamable_http",
        }
        logger.info("MCP: IOM DTM remote endpoint enabled")
    if os.getenv("MCP_UNHCR_REFUGEES_ENABLED", "false").lower() == "true":
        servers["unhcr_refugees"] = {
            "command": "npx",
            "args": ["-y", os.getenv("MCP_UNHCR_REFUGEES_PKG", "unhcr-refugees-mcp-server")],
            "env": {"npm_config_cache": "/tmp/npm-cache", "HOME": "/tmp"},
            "transport": "stdio",
        }
        logger.info("MCP: UNHCR Refugees MCP enabled (npx)")

    # Custom servers from MCP_SERVERS_JSON (dynamic registry — Faz 4).
    # Custom entries override built-ins on key clashes.
    for key, conf in _load_custom_servers().items():
        servers[key] = conf

    return servers


def _wrap_mcp_tool_sync(mcp_tool):
    """Wrap an async MCP LangChain BaseTool in a sync @tool function.

    MCP tools from langchain-mcp-adapters are async (they use asyncio internally).
    The Sightline agent is sync. This wrapper runs the async tool in a new event
    loop on a background thread, blocking until the result is available.

    For Brave Search tools, a daily rate limit is enforced to protect the
    free-tier credit budget (default 30 calls/day).
    """
    from langchain_core.tools import tool as tool_decorator

    tool_name = mcp_tool.name
    tool_desc = mcp_tool.description or f"MCP tool: {tool_name}"
    tool_args_schema = getattr(mcp_tool, "args_schema", None)

    # Check if this is a Brave Search tool (rate-limited)
    _is_brave = "brave" in tool_name.lower()

    @tool_decorator(tool_name, description=tool_desc, args_schema=tool_args_schema)
    def sync_wrapper(**kwargs):
        """Sync wrapper for async MCP tool — runs in background event loop."""

        # Brave Search daily rate limit check
        if _is_brave:
            allowed, remaining = _check_brave_rate_limit()
            if not allowed:
                logger.warning("Brave Search daily limit reached (%d/%d)", _BRAVE_DAILY_LIMIT, _BRAVE_DAILY_LIMIT)
                return f"Brave Search daily limit reached ({_BRAVE_DAILY_LIMIT} calls/day). Try again tomorrow or use news_search instead."
            logger.info("Brave Search call: %s (remaining today: %d/%d)", tool_name, remaining, _BRAVE_DAILY_LIMIT)

        def run_async():
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(mcp_tool.ainvoke(kwargs))
            finally:
                loop.close()

        # Run in a background thread to avoid blocking the main event loop
        # (gunicorn uses gthread, so we have threads available)
        result_holder = {}

        def _run():
            try:
                result_holder["result"] = run_async()
            except Exception as e:
                result_holder["error"] = e

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout=120)  # 2 min timeout per MCP tool call

        if t.is_alive():
            logger.warning("MCP tool %s timed out after 120s", tool_name)
            return f"Error: MCP tool {tool_name} timed out after 120 seconds."

        if "error" in result_holder:
            logger.error("MCP tool %s failed: %s", tool_name, result_holder["error"])
            return f"Error: {result_holder['error']}"

        return result_holder.get("result", "")

    return sync_wrapper


def init_mcp_tools(force: bool = False) -> bool:
    """Initialize MCP server connections and load tools.

    Called at startup (from relief_agent.py or server.py). Returns True if
    any MCP tools were loaded. Safe to call multiple times — only initializes
    once unless ``force=True`` (used by reload_mcp_tools).

    The actual MCP server connection happens in a background thread to avoid
    blocking the agent startup (MCP subprocess startup can take 30-60s on
    first run when npx/uvx downloads packages).
    """
    global _mcp_initialized, MCP_TOOLS

    with _mcp_lock:
        if _mcp_initialized and not force:
            return len(MCP_TOOLS) > 0
        _mcp_initialized = True  # mark as initialized immediately to prevent re-entry

    # Run MCP init in background thread — non-blocking
    def _bg_init():
        global MCP_TOOLS, MCP_TOOL_SERVERS, MCP_READY_AT
        try:
            logger.info("MCP: Background init starting — loading MCP tools...")
            mcp_tools_raw = asyncio.run(_load_mcp_tools_async_impl())
            # Always assign (even when empty) so a reload that yields no
            # tools cleanly REPLACES the old set — the agent resync hook
            # then removes the stale tools instead of keeping them.
            MCP_TOOLS = [_wrap_mcp_tool_sync(t) for t in mcp_tools_raw]
            MCP_TOOL_SERVERS = {t.name: _RAW_TOOL_SERVERS.get(t.name, "mcp") for t in MCP_TOOLS}
            if MCP_TOOLS:
                logger.info("MCP: %d tools loaded and ready (background init complete)", len(MCP_TOOLS))
            else:
                logger.info("MCP: No tools loaded (servers may not be installed)")
        except Exception as e:
            logger.warning("MCP: Background init failed (non-fatal): %s", e)
            import traceback

            logger.debug("MCP: Background init traceback: %s", traceback.format_exc())
        finally:
            # Always release waiters: failure is a valid "ready" state too,
            # otherwise the registration thread would block for 5 minutes.
            MCP_READY_AT = time.time()
            _mcp_ready_event.set()
            _fire_reload_hooks()

    t = threading.Thread(target=_bg_init, daemon=True)
    t.start()
    logger.info("MCP: Background initialization thread started (non-blocking)")

    # Return False — tools not ready yet, but will be added when ready
    # The agent will work without MCP tools until they're loaded
    return False


def reload_mcp_tools() -> bool:
    """Reload MCP tools from the current configuration (admin-triggered).

    Re-runs the startup background loader with the registry re-read from the
    environment (MCP_SERVERS_JSON + built-in env toggles). MCP_TOOLS and
    MCP_TOOL_SERVERS are atomically replaced when the new set is ready, then
    every registered reload hook fires (the agent re-syncs its tool registry,
    adding new tools and dropping tools from removed servers). In-flight tool
    calls are unaffected — each call uses its own subprocess handle.

    Returns True when a reload was started.
    """
    global _mcp_initialized
    with _mcp_lock:
        _mcp_initialized = False
        _RAW_TOOL_SERVERS.clear()
        _mcp_ready_event.clear()
    init_mcp_tools(force=True)
    return True


# Core DTM tools only — the remote server exposes 21; chat prompts pay for
# every tool schema on every turn, so we keep the essentials by default.
_DEFAULT_ALLOWLISTS: dict[str, set[str]] = {
    "iom_dtm": {
        "get_current_caseload",
        "get_displacement_trend",
        "list_countries",
        "get_country_coverage",
        "rank_locations",
        "get_displacement_data",
    },
}


def _max_tools_per_server() -> int:
    """Per-server tool cap (read at call time so operators can tune without a restart)."""
    try:
        return max(1, int(os.getenv("MCP_MAX_TOOLS_PER_SERVER", "40")))
    except ValueError:
        return 40


def _server_tool_allowlist(server: str) -> set[str] | None:
    """Per-server tool allowlist from env, else the built-in default.

    `MCP_TOOL_ALLOWLIST_<SERVER>` (comma-separated) overrides the default;
    an empty value means "all tools". Unknown servers have no default.
    """
    env_key = f"MCP_TOOL_ALLOWLIST_{server.upper()}"
    raw = os.getenv(env_key, "").strip()
    if raw:
        return {part.strip() for part in raw.split(",") if part.strip()}
    return _DEFAULT_ALLOWLISTS.get(server)


def _filter_tools(server: str, tools: list) -> list:
    """Apply the allowlist/per-server cap so prompt size stays bounded."""
    allow = _server_tool_allowlist(server)
    if allow:
        tools = [t for t in tools if t.name in allow]
    cap = _max_tools_per_server()
    if len(tools) > cap:
        logger.warning(
            "MCP: %s exposes %d tools; capping at %d (set %s to change)",
            server,
            len(tools),
            cap,
            f"MCP_TOOL_ALLOWLIST_{server.upper()}",
        )
        tools = tools[:cap]
    return tools


async def _load_mcp_tools_async_impl() -> list:
    """Async implementation: connect to MCP servers and load tools."""
    from langchain_mcp_adapters.client import MultiServerMCPClient

    servers = _configure_servers()
    if not servers:
        logger.info("MCP: No servers configured. Skipping MCP integration.")
        return []

    logger.info("MCP: Connecting to %d server(s): %s", len(servers), list(servers.keys()))

    # Load tools from each server separately so one failure doesn't block others
    all_tools = []
    for name, conf in servers.items():
        try:
            logger.info("MCP: Connecting to %s...", name)
            client = MultiServerMCPClient({name: conf})
            tools = await client.get_tools()
            raw_count = len(tools)
            tools = _filter_tools(name, tools)
            if len(tools) != raw_count:
                logger.info("MCP: %s — %d/%d tools kept (allowlist)", name, len(tools), raw_count)
            for t in tools:
                _RAW_TOOL_SERVERS[t.name] = name
            logger.info("MCP: %s — %d tools loaded", name, len(tools))
            all_tools.extend(tools)
        except Exception as e:
            logger.warning("MCP: %s failed (non-fatal, other servers continue): %s", name, e)

    logger.info("MCP: Total %d tools from %d server(s)", len(all_tools), len(servers))
    for t in all_tools:
        logger.info("MCP:   - %s: %s", t.name, (t.description or "")[:80])

    return all_tools


def get_mcp_tools() -> list:
    """Return the list of sync-wrapped MCP tools. Empty if not initialized."""
    return MCP_TOOLS
