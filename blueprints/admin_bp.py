"""
blueprints/admin_bp.py — Admin routes extracted from server.py.

Flask Blueprint for all /api/admin/* endpoints.

Register in server.py with:
    from blueprints.admin_bp import admin_bp
    app.register_blueprint(admin_bp)
"""

import csv
import io
import json
import logging
import time as _time
from datetime import UTC, datetime
from pathlib import Path

from flask import Blueprint, Response, jsonify, request

from auth import _admins, current_uid, require_admin
from blueprints.helpers import _chats_db, _log_audit, _log_event
from config import OUTPUT_REPORTS_DIR

logger = logging.getLogger(__name__)

admin_bp = Blueprint("admin", __name__, url_prefix="/api/admin")


# =============================================================================
# MCP registry management (dynamic MCP — BYOK_ROADMAP_TR.md Faz 4)
# =============================================================================


@admin_bp.route("/mcp/status", methods=["GET"])
@require_admin
def admin_mcp_status():
    """Configured MCP servers + loaded tools (observability for reloads)."""
    import mcp_integration

    servers = mcp_integration._configure_servers()
    return jsonify(
        {
            "servers": sorted(servers.keys()),
            "tool_count": len(mcp_integration.MCP_TOOLS),
            "ready": mcp_integration._mcp_ready_event.is_set(),
            "ready_at": mcp_integration.MCP_READY_AT,
            "tools": [
                {"name": t.name, "server": mcp_integration.MCP_TOOL_SERVERS.get(t.name, "mcp")}
                for t in mcp_integration.MCP_TOOLS
            ],
        }
    )


@admin_bp.route("/mcp/reload", methods=["POST"])
@require_admin
def admin_mcp_reload():
    """Reload MCP servers from the current configuration (env/MCP_SERVERS_JSON).

    Query params:
      wait=<seconds>  block up to N s for the reload to finish and return the
                      agent tool-registry diff (default: return immediately).
    """
    import mcp_integration

    started = mcp_integration.reload_mcp_tools()
    _log_audit(current_uid(), "mcp_reload", "mcp_servers", {"started": started})
    if not started:
        return jsonify({"status": "reload_failed_to_start"}), 500

    wait_s = request.args.get("wait", type=int)
    if not wait_s or wait_s <= 0:
        return jsonify({"status": "reload_started"}), 202

    mcp_integration._mcp_ready_event.wait(timeout=min(wait_s, 120))
    if not mcp_integration._mcp_ready_event.is_set():
        return jsonify({"status": "reload_timeout", "hint": "poll /api/admin/mcp/status"}), 202

    diff = {}
    try:
        from agent.relief_agent import resync_mcp_tools

        diff = resync_mcp_tools()
    except Exception as e:
        logger.warning("MCP reload agent resync failed: %s", e)
    return jsonify({"status": "reload_complete", "diff": diff})


# =============================================================================
# Admin routes
# =============================================================================


@admin_bp.route("/users", methods=["GET"])
@require_admin
def api_admin_users():
    """List all Firebase Auth users with their roles.  Admin only."""
    from auth import _firebase_app

    fb = _firebase_app()
    if not fb:
        return jsonify({"error": "Firebase not configured"}), 503
    try:
        from firebase_admin import auth as firebase_auth

        users = []
        page = firebase_auth.list_users()
        for user_record in page.users:
            role = (user_record.custom_claims or {}).get("role", "free")
            # Fallback: check ADMIN_UIDS
            if role == "free" and user_record.uid in _admins():
                role = "admin"
            users.append(
                {
                    "uid": user_record.uid,
                    "email": user_record.email or "",
                    "displayName": user_record.display_name or "",
                    "role": role,
                    "disabled": user_record.disabled,
                }
            )
        return jsonify({"users": users})
    except Exception as exc:
        logger.error("api_admin_users error: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to list users"}), 500


@admin_bp.route("/users/<uid>/role", methods=["PUT"])
@require_admin
def api_admin_set_role(uid):
    """Set a user's role via Firebase Custom Claims.  Admin only."""
    from auth import ROLE_HIERARCHY, set_user_role

    data = request.get_json(silent=True) or {}
    new_role = (data.get("role") or "").strip().lower()
    if new_role not in ROLE_HIERARCHY:
        return jsonify({"error": f"Invalid role. Must be one of: {', '.join(ROLE_HIERARCHY)}"}), 400
    success = set_user_role(uid, new_role)
    if not success:
        return jsonify({"error": "Failed to set role — Firebase Admin SDK not available or user not found"}), 500
    logger.info("api_admin_set_role: uid=%s → role=%s (by admin=%s)", uid, new_role, current_uid())
    _log_event(current_uid(), "role_changed", {"target_uid": uid, "new_role": new_role})
    _log_audit(current_uid(), "role_changed", uid, {"new_role": new_role})
    return jsonify({"ok": True, "uid": uid, "role": new_role})


@admin_bp.route("/users/<uid>", methods=["GET"])
@require_admin
def api_admin_get_user(uid):
    """Get a single user's details including role.  Admin only."""
    from auth import _firebase_app

    fb = _firebase_app()
    if not fb:
        return jsonify({"error": "Firebase not configured"}), 503
    try:
        from firebase_admin import auth as firebase_auth

        user_record = firebase_auth.get_user(uid)
        role = (user_record.custom_claims or {}).get("role", "free")
        if role == "free" and user_record.uid in _admins():
            role = "admin"
        return jsonify(
            {
                "uid": user_record.uid,
                "email": user_record.email or "",
                "displayName": user_record.display_name or "",
                "role": role,
                "disabled": user_record.disabled,
            }
        )
    except Exception as exc:
        logger.error("api_admin_get_user error: %s", exc, exc_info=True)
        return jsonify({"error": "User not found"}), 404


@admin_bp.route("/analytics")
@require_admin
def api_admin_analytics():
    """Analytics dashboard data — admin only. Aggregates from events + users tables."""
    conn = _chats_db()
    try:
        # 1. User metrics
        total_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        # Daily Active Users (users with events in last 24h)
        dau = conn.execute(
            "SELECT COUNT(DISTINCT uid) FROM events WHERE ts > ? AND uid != ''", (_time.time() - 86400,)
        ).fetchone()[0]
        # Weekly Active Users
        wau = conn.execute(
            "SELECT COUNT(DISTINCT uid) FROM events WHERE ts > ? AND uid != ''", (_time.time() - 7 * 86400,)
        ).fetchone()[0]
        # New users this week
        new_this_week = conn.execute(
            "SELECT COUNT(*) FROM users WHERE created_at > ?", (_time.time() - 7 * 86400,)
        ).fetchone()[0]
        # Role breakdown
        role_breakdown = conn.execute("SELECT role, COUNT(*) as cnt FROM users GROUP BY role").fetchall()

        # 2. Event counts (last 30 days, top events)
        event_counts = conn.execute(
            """
            SELECT event, COUNT(*) as cnt
            FROM events
            WHERE ts > ?
            GROUP BY event
            ORDER BY cnt DESC
            LIMIT 20
        """,
            (_time.time() - 30 * 86400,),
        ).fetchall()

        # 3. DAU trend (last 14 days)
        dau_trend = conn.execute(
            """
            SELECT date(ts, 'unixepoch') as day, COUNT(DISTINCT uid) as users
            FROM events
            WHERE ts > ? AND uid != ''
            GROUP BY day
            ORDER BY day DESC
            LIMIT 14
        """,
            (_time.time() - 14 * 86400,),
        ).fetchall()

        # 4. Top SITREP runs (by country)
        sitrep_runs = conn.execute(
            """
            SELECT json_extract(props, '$.country') as country, COUNT(*) as cnt
            FROM events
            WHERE event = 'sitrep_run_started' AND ts > ?
            GROUP BY country
            ORDER BY cnt DESC
            LIMIT 10
        """,
            (_time.time() - 30 * 86400,),
        ).fetchall()

        # 5. Recent users (last 10 signups)
        recent_users = conn.execute("""
            SELECT uid, email, role, created_at, last_seen
            FROM users
            ORDER BY created_at DESC
            LIMIT 10
        """).fetchall()

        # 6. Event timeline (last 7 days, daily counts)
        event_timeline = conn.execute(
            """
            SELECT date(ts, 'unixepoch') as day, COUNT(*) as cnt
            FROM events
            WHERE ts > ?
            GROUP BY day
            ORDER BY day DESC
            LIMIT 7
        """,
            (_time.time() - 7 * 86400,),
        ).fetchall()

        # 7. Bulletin views (last 30 days)
        bulletin_views = conn.execute(
            """
            SELECT json_extract(props, '$.filename') as filename, COUNT(*) as cnt
            FROM events
            WHERE event = 'bulletin_viewed' AND ts > ?
            GROUP BY filename
            ORDER BY cnt DESC
            LIMIT 10
        """,
            (_time.time() - 30 * 86400,),
        ).fetchall()

        # 8. SEO public page views (last 30 days, per path)
        public_page_views = conn.execute(
            "SELECT date, path, count FROM page_views "
            "WHERE date >= date('now', '-30 days') ORDER BY date DESC, count DESC LIMIT 200"
        ).fetchall()

        result = {
            "users": {
                "total": total_users,
                "dau": dau,
                "wau": wau,
                "new_this_week": new_this_week,
                "role_breakdown": {r["role"]: r["cnt"] for r in role_breakdown},
            },
            "events": {
                "top_events": [{"event": r["event"], "count": r["cnt"]} for r in event_counts],
                "timeline": [{"day": r["day"], "count": r["cnt"]} for r in event_timeline],
            },
            "dau_trend": [{"day": r["day"], "users": r["users"]} for r in dau_trend],
            "sitrep_runs": [{"country": r["country"] or "Unknown", "count": r["cnt"]} for r in sitrep_runs],
            "bulletin_views": [{"filename": r["filename"] or "Unknown", "count": r["cnt"]} for r in bulletin_views],
            "public_page_views": [
                {"date": r["date"], "path": r["path"], "count": r["count"]} for r in public_page_views
            ],
            "recent_users": [
                {
                    "uid": r["uid"],
                    "email": r["email"],
                    "role": r["role"],
                    "created_at": r["created_at"],
                    "last_seen": r["last_seen"],
                }
                for r in recent_users
            ],
        }
        return jsonify(result)
    except Exception as exc:
        logger.error("api_admin_analytics error: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to load analytics"}), 500
    finally:
        conn.close()


@admin_bp.route("/growth/leads", methods=["GET"])
@require_admin
def api_admin_growth_leads():
    """Recent consent-based acquisition leads (admin-only, no email sending)."""
    from growth import leads

    try:
        return jsonify({"leads": leads.list_leads(limit=500), "count": leads.count_leads()})
    except Exception as exc:
        logger.error("api_admin_growth_leads failed: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to load leads"}), 500


@admin_bp.route("/growth/funnel", methods=["GET"])
@require_admin
def api_admin_growth_funnel():
    """First-party acquisition funnel: public demo views → leads → guest chats."""
    from growth import leads

    try:
        days = max(1, min(int(request.args.get("days", 30)), 365))
        since = _time.time() - days * 86400
        cutoff_date = datetime.fromtimestamp(since, tz=UTC).date().isoformat()
        conn = _chats_db()
        try:
            demo_views = int(
                conn.execute(
                    "SELECT COALESCE(SUM(count),0) FROM page_views WHERE path = '/demo' AND date >= ?",
                    (cutoff_date,),
                ).fetchone()[0]
            )
            guest_messages = int(
                conn.execute(
                    "SELECT COUNT(*) FROM events WHERE event = 'chat_message_sent' "
                    "AND ts >= ? AND json_extract(props, '$.role') = 'guest'",
                    (since,),
                ).fetchone()[0]
            )
            lead_events = int(
                conn.execute(
                    "SELECT COUNT(*) FROM events WHERE event = 'lead_captured' AND ts >= ?", (since,)
                ).fetchone()[0]
            )
        finally:
            conn.close()
        lead_count = leads.count_leads_since(since)
        sources = leads.leads_by_source(since)
        conversion = round((lead_count / demo_views) * 100, 1) if demo_views else 0.0
        return jsonify(
            {
                "days": days,
                "demo_views": demo_views,
                "guest_messages": guest_messages,
                "lead_events": lead_events,
                "leads": lead_count,
                "conversion_pct": conversion,
                "sources": sources,
            }
        )
    except Exception as exc:
        logger.error("api_admin_growth_funnel failed: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to load growth funnel"}), 500


@admin_bp.route("/growth/leads.csv", methods=["GET"])
@require_admin
def api_admin_growth_leads_csv():
    """Download consenting leads as CSV for import into an email tool."""
    from growth import leads

    try:
        rows = leads.list_leads(limit=1000)
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["email", "name", "organization", "source", "utm_json", "consented_at"])
        for row in rows:
            writer.writerow(
                [
                    row.get("email", ""),
                    row.get("name", ""),
                    row.get("organization", ""),
                    row.get("source", ""),
                    row.get("utm_json", "{}"),
                    datetime.fromtimestamp(float(row.get("created_at") or 0), tz=UTC).isoformat(),
                ]
            )
        filename = f"sightline-leads-{datetime.now(UTC).date().isoformat()}.csv"
        return Response(
            out.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except Exception as exc:
        logger.error("api_admin_growth_leads_csv failed: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to export leads"}), 500


@admin_bp.route("/audit", methods=["GET"])
@require_admin
def api_admin_audit():
    """Admin audit trail (role/config/deletes/eval/calibration actions)."""
    try:
        days = max(1, min(int(request.args.get("days", 30)), 365))
        limit = max(1, min(int(request.args.get("limit", 100)), 500))
        cutoff = _time.time() - days * 86400
        conn = _chats_db()
        try:
            rows = conn.execute(
                "SELECT id, ts, uid, event, props FROM events "
                "WHERE event LIKE 'audit:%' AND ts >= ? ORDER BY id DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
        finally:
            conn.close()
        events = []
        for r in rows:
            try:
                props = json.loads(r["props"] or "{}")
            except (ValueError, TypeError):
                props = {}
            events.append(
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "uid": r["uid"],
                    "action": str(r["event"]).split("audit:", 1)[-1],
                    "props": props,
                }
            )
        return jsonify({"events": events, "days": days})
    except Exception as exc:
        logger.error("api_admin_audit failed: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to load audit log"}), 500


@admin_bp.route("/config", methods=["GET"])
@require_admin
def api_admin_config():
    """Get current runtime config values. Admin only."""
    from config import ACTIVE_MODEL, LLM_MODEL, LLM_PROVIDER, MODEL_MAX_TOKENS, MODEL_TEMPERATURE

    return jsonify(
        {
            "ACTIVE_MODEL": ACTIVE_MODEL,
            "LLM_MODEL": LLM_MODEL,
            "LLM_PROVIDER": LLM_PROVIDER,
            "MODEL_TEMPERATURE": MODEL_TEMPERATURE,
            "MODEL_MAX_TOKENS": MODEL_MAX_TOKENS,
        }
    )


@admin_bp.route("/config", methods=["POST"])
@require_admin
def api_admin_update_config():
    """Update .env config values and reload config. Admin only.

    Accepts JSON body with key-value pairs to update in the .env file.
    Only whitelisted keys are allowed. After updating .env, reloads config
    and reinitializes the LLM model.
    """
    ALLOWED_KEYS = {
        "ACTIVE_MODEL",
        "LLM_MODEL",
        "MODEL_TEMPERATURE",
        "MODEL_MAX_TOKENS",
        "LLM_MODEL_QUESTIONS",
        "LLM_MODEL_FILTER",
        "LLM_MODEL_ANSWERS",
    }
    # Validation regex per key type — prevents .env injection (newline in value
    # could add arbitrary env keys like ADMIN_UIDS=attacker-uid)
    import re as _re

    _VALUE_PATTERNS = {
        "ACTIVE_MODEL": _re.compile(r"^[a-zA-Z0-9._/:-]+$"),
        "LLM_MODEL": _re.compile(r"^[a-zA-Z0-9._/:-]+$"),
        "LLM_MODEL_QUESTIONS": _re.compile(r"^[a-zA-Z0-9._/:-]+$"),
        "LLM_MODEL_FILTER": _re.compile(r"^[a-zA-Z0-9._/:-]+$"),
        "LLM_MODEL_ANSWERS": _re.compile(r"^[a-zA-Z0-9._/:-]+$"),
        "MODEL_TEMPERATURE": _re.compile(r"^[0-9.]+$"),
        "MODEL_MAX_TOKENS": _re.compile(r"^[0-9]+$"),
    }
    data = request.get_json(silent=True) or {}
    updates = {}
    for k, v in data.items():
        if k not in ALLOWED_KEYS:
            continue
        # Reject newlines, carriage returns, and null bytes (env injection)
        sv = str(v).strip()
        if any(c in sv for c in ("\n", "\r", "\0")):
            return jsonify({"error": f"Invalid value for {k}: contains newline or null byte"}), 400
        pattern = _VALUE_PATTERNS.get(k)
        if pattern and not pattern.match(sv):
            return jsonify({"error": f"Invalid value for {k}: must match {pattern.pattern}"}), 400
        updates[k] = sv
    if not updates:
        return jsonify({"error": f"No valid keys. Allowed: {', '.join(sorted(ALLOWED_KEYS))}"}), 400

    # Read existing .env
    env_path = Path(__file__).resolve().parent.parent / ".env"
    lines = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    # Update or add each key
    updated_keys = set()
    for i, line in enumerate(lines):
        stripped = line.strip()
        if "=" in stripped and not stripped.startswith("#"):
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                lines[i] = f"{key}={updates[key]}"
                updated_keys.add(key)
    # Add keys not yet in the file
    for key in updates:
        if key not in updated_keys:
            lines.append(f"{key}={updates[key]}")

    # Write back
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    logger.info("api_admin_update_config: Updated .env keys: %s", list(updates.keys()))
    _log_audit(current_uid(), "config_updated", "env", {"keys": sorted(updates.keys())})

    # Reload config module
    import importlib

    import config as config_module

    importlib.reload(config_module)
    # Re-import updated values into server module
    global ACTIVE_MODEL
    ACTIVE_MODEL = config_module.ACTIVE_MODEL
    logger.info("api_admin_update_config: ACTIVE_MODEL is now %s", ACTIVE_MODEL)

    # Reinitialize the LLM model if agent is loaded
    try:
        from agent.model import reinitialize_model

        reinitialize_model()
        logger.info("api_admin_update_config: LLM model reinitialized successfully")
    except Exception as e:
        logger.warning("api_admin_update_config: Could not reinitialize model: %s", e)

    return jsonify(
        {
            "ok": True,
            "updated": list(updates.keys()),
            "ACTIVE_MODEL": config_module.ACTIVE_MODEL,
            "LLM_MODEL": config_module.LLM_MODEL,
        }
    )


@admin_bp.route("/sitrep/<filename>", methods=["DELETE"])
@require_admin
def api_admin_delete_sitrep(filename):
    """Delete a SITREP report file (admin only)."""
    if ".." in filename or "/" in filename or "\\" in filename:
        return jsonify({"error": "Invalid filename"}), 400
    base = OUTPUT_REPORTS_DIR.resolve()
    path = (OUTPUT_REPORTS_DIR / filename).resolve()
    if not path.is_relative_to(base):
        return jsonify({"error": "Invalid filename"}), 400
    if not path.exists():
        return jsonify({"error": "Report not found"}), 404
    try:
        path.unlink()
        _log_event(current_uid(), "sitrep_deleted", {"filename": filename})
        _log_audit(current_uid(), "sitrep_deleted", filename)
        return jsonify({"message": "Report deleted"})
    except Exception as e:
        logger.error(f"api_admin_delete_sitrep error: {filename}, {e}")
        return jsonify({"error": "Internal server error"}), 500


@admin_bp.route("/bulletin/<filename>", methods=["DELETE"])
@require_admin
def api_admin_delete_bulletin(filename):
    """Delete a weekly bulletin file (admin only)."""
    if ".." in filename or "/" in filename or "\\" in filename:
        return jsonify({"error": "Invalid filename"}), 400
    from sitrep.weekly_bulletin import BULLETINS_DIR

    base = BULLETINS_DIR.resolve()
    path = (BULLETINS_DIR / filename).resolve()
    if not path.is_relative_to(base):
        return jsonify({"error": "Invalid filename"}), 400
    if not path.exists():
        return jsonify({"error": "Bulletin not found"}), 404
    try:
        path.unlink()
        _log_event(current_uid(), "bulletin_deleted", {"filename": filename})
        _log_audit(current_uid(), "bulletin_deleted", filename)
        return jsonify({"message": "Bulletin deleted"})
    except Exception as e:
        logger.error(f"api_admin_delete_bulletin error: {filename}, {e}")
        return jsonify({"error": "Internal server error"}), 500


# =============================================================================
# Data sources (datasources registry — docs/ROADMAP_CORE_FOCUS.md Phase 1)
# =============================================================================


@admin_bp.route("/sources", methods=["GET"])
@require_admin
def admin_sources_health():
    """Per-source configuration, report-corpus coverage and MCP tool state.

    Values are aggregate only — never secret material. Used by the admin
    Sources view and by operators adding a new data source.
    """
    from datasources import health_report

    return jsonify(health_report())


@admin_bp.route("/sources/<key>", methods=["GET"])
@require_admin
def admin_source_detail(key: str):
    """One source's declaration + corpus slice (404 for unknown keys)."""
    from datasources import corpus_stats, get_source

    spec = get_source(key)
    if spec is None:
        return jsonify({"error": "Unknown source", "key": key}), 404
    corpus = corpus_stats()
    return jsonify(
        {
            "key": spec.key,
            "label": spec.label,
            "category": spec.category,
            "docs_url": spec.docs_url,
            "auth_env": list(spec.auth_env),
            "enable_env": list(spec.enable_env),
            "keyless": spec.keyless,
            "rate_limit": spec.rate_limit,
            "cache_ttl_s": spec.cache_ttl_s,
            "notes": spec.notes,
            "feeds_corpus": spec.feeds_corpus,
            # Publisher coverage is corpus-wide; only meaningful for the
            # ingestion channel (ReliefWeb) rather than statistics APIs.
            "corpus": (
                {
                    "total_reports": corpus.get("total_reports", 0),
                    "publishers_total": corpus.get("publishers_total", 0),
                    "latest_date": corpus.get("latest_date", ""),
                    "top_publishers": corpus.get("top_publishers", []),
                }
                if spec.feeds_corpus
                else {}
            ),
        }
    )


@admin_bp.route("/sources/indicators", methods=["GET"])
@require_admin
def admin_indicator_store():
    """Tiered indicator store snapshot + data-quality report + ingest run state."""
    from datasources import indicator_quality_report, indicator_summary

    # A04 additive: instrumented source run state (fetch health, last success,
    # error class). Guarded so a missing/locked ledger DB never breaks the view.
    try:
        from reliefweb_api.ingest_status import indicator_source_status

        source_runs = indicator_source_status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("indicator source run state unavailable: %s", exc)
        source_runs = {
            "available": False,
            "status": "unavailable",
            "reason": f"{type(exc).__name__}: {exc}",
            "sources": {},
            "run_history": [],
        }

    return jsonify(
        {
            "summary": indicator_summary(),
            "quality": indicator_quality_report(),
            "source_runs": source_runs,
        }
    )


@admin_bp.route("/sources/indicators/latest", methods=["GET"])
@require_admin
def admin_indicator_latest():
    """Latest readings, filterable: indicator, country, source, tier, limit."""
    from datasources import latest_indicators

    try:
        rows = latest_indicators(
            indicator=request.args.get("indicator") or None,
            country_iso3=request.args.get("country") or None,
            source=request.args.get("source") or None,
            tier=request.args.get("tier") or None,
            limit=request.args.get("limit", type=int) or 200,
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"count": len(rows), "points": rows})


@admin_bp.route("/data/overview", methods=["GET"])
@require_admin
def admin_data_overview():
    """Aggregate state of every local data store (counts, dates, retention, ingest, coverage).

    Aggregates only: no row contents are returned.
    """
    from datasources.overview import data_overview

    resp = jsonify(data_overview())
    resp.headers["Cache-Control"] = "no-store"
    return resp


@admin_bp.route("/mcp/sitrep-quality", methods=["GET"])
@require_admin
def api_admin_sitrep_quality():
    """Score distribution of SITREP drafts submitted by assistants (no text stored)."""
    import os

    from mcp_server import quality_log

    try:
        quality_log.configure(os.getenv("MCP_EVENTS_DB_PATH", "/app/mcpdata/mcp_events.db"))
        days = int(request.args.get("days", 30))
        return jsonify(quality_log.summary(days=days))
    except Exception as exc:  # noqa: BLE001
        logger.error("api_admin_sitrep_quality failed: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to load SITREP quality summary"}), 500


@admin_bp.route("/mcp/quotas", methods=["GET"])
@require_admin
def api_admin_mcp_quotas():
    """Tier limits plus administrator-assigned tiers and per-user overrides."""
    import os

    from mcp_server import quota

    quota.configure(os.getenv("MCP_EVENTS_DB_PATH", "/app/mcpdata/mcp_events.db"))
    return jsonify({"tiers": quota.tier_limits(), "assigned": quota.list_overrides()})


@admin_bp.route("/mcp/user-tier", methods=["POST"])
@require_admin
def api_admin_mcp_set_tier():
    """Assign a tier to a user (premium/admin/...). Premium raises their limits."""
    import os

    from mcp_server import quota

    quota.configure(os.getenv("MCP_EVENTS_DB_PATH", "/app/mcpdata/mcp_events.db"))
    data = request.get_json(silent=True) or {}
    uid = str(data.get("uid") or "").strip()
    tier = str(data.get("tier") or "").strip()
    if not uid or not tier:
        return jsonify({"error": "uid and tier are required"}), 400
    if not quota.set_user_tier(uid, tier):
        return jsonify({"error": f"unknown tier {tier!r}", "tiers": sorted(quota.tier_limits())}), 400
    _log_event(current_uid(), "mcp_user_tier_set", {"uid": uid[:64], "tier": tier[:32]})
    return jsonify({"ok": True, "uid": uid, "tier": tier})


@admin_bp.route("/mcp/user-tier/<uid>", methods=["DELETE"])
@require_admin
def api_admin_mcp_clear_tier(uid: str):
    import os

    from mcp_server import quota

    quota.configure(os.getenv("MCP_EVENTS_DB_PATH", "/app/mcpdata/mcp_events.db"))
    return jsonify({"ok": quota.clear_user_tier(uid)})


@admin_bp.route("/mcp/quota-overrides", methods=["POST"])
@require_admin
def api_admin_mcp_set_override():
    """Set an explicit per-user limit for one group (index/live/generate)."""
    import os

    from mcp_server import quota

    quota.configure(os.getenv("MCP_EVENTS_DB_PATH", "/app/mcpdata/mcp_events.db"))
    data = request.get_json(silent=True) or {}
    uid = str(data.get("uid") or "").strip()
    group = str(data.get("group") or "").strip()
    try:
        limit = int(data.get("limit"))
    except (TypeError, ValueError):
        return jsonify({"error": "limit must be an integer"}), 400
    if not uid or not quota.set_override(uid, group, limit):
        return jsonify({"error": "uid, group (index|live|generate) and a non-negative limit are required"}), 400
    _log_event(current_uid(), "mcp_quota_override_set", {"uid": uid[:64], "group": group, "limit": limit})
    return jsonify({"ok": True, "uid": uid, "group": group, "limit": limit})


@admin_bp.route("/mcp/quota-overrides/<uid>/<group>", methods=["DELETE"])
@require_admin
def api_admin_mcp_clear_override(uid: str, group: str):
    import os

    from mcp_server import quota

    quota.configure(os.getenv("MCP_EVENTS_DB_PATH", "/app/mcpdata/mcp_events.db"))
    return jsonify({"ok": quota.clear_override(uid, group)})


@admin_bp.route("/access-requests", methods=["GET"])
@require_admin
def api_admin_access_requests():
    """Quota-increase requests captured on /connect (newest first)."""
    from growth import access_requests

    try:
        return jsonify(
            {
                "requests": access_requests.list_requests(limit=int(request.args.get("limit", 100))),
                "total": access_requests.count(),
            }
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("api_admin_access_requests failed: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to load access requests"}), 500


@admin_bp.route("/data-quality/scorecard", methods=["GET"])
@require_admin
def api_admin_data_quality_scorecard():
    """Per-source usability scorecard (coverage, freshness, validity, duplicates)."""
    from datasources.scorecard import build_scorecard

    try:
        return jsonify(build_scorecard())
    except Exception as exc:  # noqa: BLE001
        logger.error("api_admin_data_quality_scorecard failed: %s", exc, exc_info=True)
        return jsonify({"error": "Failed to build scorecard"}), 500


@admin_bp.route("/mcp/static-client", methods=["GET"])
@require_admin
def api_admin_mcp_static_client():
    """Client id/secret for assistants that cannot do dynamic registration.

    Gemini asks users for an OAuth client id + secret. Administrators copy these
    from here once per organisation; they are not exposed on the public page.
    """
    import os

    configured = bool(os.getenv("MCP_OAUTH_STATIC_CLIENT_SECRET", "").strip())
    return jsonify(
        {
            "enabled": configured,
            "client_id": os.getenv("MCP_OAUTH_STATIC_CLIENT_ID", "sightline-gemini"),
            "client_name": os.getenv("MCP_OAUTH_STATIC_CLIENT_NAME", "Google Gemini"),
            "client_secret": os.getenv("MCP_OAUTH_STATIC_CLIENT_SECRET", ""),
            "redirect_hosts": os.getenv("MCP_OAUTH_STATIC_REDIRECT_HOSTS", "googleusercontent.com,google.com").split(
                ","
            ),
            "note": "Share only with your organisation's administrators; rotate by changing "
            "MCP_OAUTH_STATIC_CLIENT_SECRET and redeploying."
            if configured
            else "Static client disabled: set MCP_OAUTH_STATIC_CLIENT_SECRET to enable Gemini.",
        }
    )


@admin_bp.route("/mcp/usage", methods=["GET"])
@require_admin
def admin_mcp_usage():
    """MCP usage aggregates: calls by tool/day, quota rejections, p95 latency."""
    from mcp_server import audit, quota

    try:
        days = max(1, min(int(request.args.get("days", 7)), 90))
    except (TypeError, ValueError):
        days = 7
    return jsonify(
        {
            "usage": audit.stats(days=days),
            "burst_limit_per_minute": quota.burst_limit(),
            "tier_limits": quota.tier_limits(),
        }
    )


@admin_bp.route("/data-quality", methods=["GET"])
@require_admin
def admin_data_quality():
    """Corpus/indicator quality gates (roadmap Phase 1)."""
    from datasources import quality

    return jsonify(quality.report())
