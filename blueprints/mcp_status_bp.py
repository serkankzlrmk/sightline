"""
blueprints/mcp_status_bp.py — "is my assistant connection actually working?"

The in-app Connect wizard can tell a user far more than a static checklist: when
their assistant has been used, Sightline already records it (OAuth tokens per
client and the per-call audit rows). This endpoint joins those two stores so the
wizard can show a real green/red signal instead of asking the user to trust it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import UTC, datetime
from urllib.request import urlopen

from flask import Blueprint, jsonify

from auth import current_uid, require_auth

mcp_status_bp = Blueprint("mcp_status", __name__)

_DEFAULT_OAUTH_DB = "/app/mcpdata/mcp_oauth.db"
_DEFAULT_EVENTS_DB = "/app/mcpdata/mcp_events.db"
_DEFAULT_HEALTH_URL = "http://sightline-mcp:8000/healthz"


def _iso(epoch: float | int | None) -> str:
    if not epoch:
        return ""
    return datetime.fromtimestamp(float(epoch), UTC).isoformat(timespec="seconds")


def _read_only(db_path: str) -> sqlite3.Connection | None:
    """Open an MCP state DB read-only; None when the file is absent (dev)."""
    if not db_path or not os.path.exists(db_path):
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=3)
        conn.row_factory = sqlite3.Row
        return conn
    except sqlite3.Error:
        return None


def _probe_service() -> dict:
    url = os.getenv("MCP_HEALTH_URL", _DEFAULT_HEALTH_URL)
    try:
        with urlopen(url, timeout=2.5) as resp:  # noqa: S310 — internal container URL
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        return {"ok": True, **payload}
    except Exception as exc:  # noqa: BLE001 — probing only
        return {"ok": False, "error": type(exc).__name__}


def _clients(db_path: str, uid: str) -> list[dict]:
    conn = _read_only(db_path)
    if conn is None:
        return []
    try:
        rows = conn.execute(
            "SELECT client_id, MAX(created_at) AS last_seen, COUNT(*) AS tokens "
            "FROM oauth_tokens WHERE uid = ? AND kind = 'access' AND revoked_at IS NULL "
            "GROUP BY client_id ORDER BY last_seen DESC",
            (uid,),
        ).fetchall()
        return [{"client_id": r["client_id"], "last_seen": _iso(r["last_seen"]), "tokens": r["tokens"]} for r in rows]
    except sqlite3.Error:
        return []
    finally:
        conn.close()


def _tool_calls(db_path: str, uid: str) -> dict:
    empty = {"total": 0, "last_at": "", "last_tool": "", "tools": [], "errors": 0}
    conn = _read_only(db_path)
    if conn is None:
        return empty
    try:
        row = conn.execute(
            "SELECT COUNT(*) AS total, MAX(ts) AS last_ts, "
            "SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS errors "
            "FROM mcp_events WHERE uid = ?",
            (uid,),
        ).fetchone()
        total = int(row["total"] or 0)
        if total == 0:
            return empty
        last_tool = ""
        last = conn.execute("SELECT tool FROM mcp_events WHERE uid = ? ORDER BY ts DESC LIMIT 1", (uid,)).fetchone()
        if last:
            last_tool = last["tool"]
        tools = [
            r["tool"]
            for r in conn.execute(
                "SELECT tool, COUNT(*) AS n FROM mcp_events WHERE uid = ? GROUP BY tool ORDER BY n DESC LIMIT 8",
                (uid,),
            ).fetchall()
        ]
        return {
            "total": total,
            "last_at": _iso(row["last_ts"]),
            "last_tool": last_tool,
            "tools": tools,
            "errors": int(row["errors"] or 0),
        }
    except sqlite3.Error:
        return empty
    finally:
        conn.close()


def _active_api_keys(db_path: str, uid: str) -> int:
    conn = _read_only(db_path)
    if conn is None:
        return 0
    try:
        row = conn.execute("SELECT COUNT(*) AS n FROM api_keys WHERE uid = ? AND revoked_at IS NULL", (uid,)).fetchone()
        return int(row["n"] or 0)
    except sqlite3.Error:
        return 0
    finally:
        conn.close()


@mcp_status_bp.route("/api/mcp/connection-status", methods=["GET"])
@require_auth
def api_mcp_connection_status():
    """Per-user connection health: service, connected clients, real tool calls."""
    uid = current_uid()
    oauth_db = os.getenv("MCP_OAUTH_DB_PATH", _DEFAULT_OAUTH_DB)
    events_db = os.getenv("MCP_EVENTS_DB_PATH", _DEFAULT_EVENTS_DB)

    clients = _clients(oauth_db, uid)
    calls = _tool_calls(events_db, uid)
    keys = _active_api_keys(oauth_db, uid)
    service = _probe_service()

    connected = bool(clients or calls["total"] or keys)
    return jsonify(
        {
            "ok": True,
            "service": service,
            "connected": connected,
            "clients": clients,
            "tool_calls": calls,
            "api_keys": keys,
            "checked_at": _iso(time.time()),
            "hint": (
                "Your assistant has used Sightline."
                if calls["total"]
                else "Connected, but no tool call yet — ask your assistant a question about a crisis."
                if (clients or keys)
                else "No connection seen yet for this account. Connect then ask one question."
            ),
        }
    )
