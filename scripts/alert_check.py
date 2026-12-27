#!/usr/bin/env python3
"""scripts/alert_check.py — threshold-based alerts for Sightline.

Designed for cron (every 5 minutes), not an in-process thread: survives gunicorn
restarts and never blocks a request.

Checks:
- 5xx rate over a short window (error_stats_minute)
- tool error rate over the last day (obs.db tool_calls)
- optional /api/health status (pass --health-url)
- nightly backup health from the artifact manifest written by
  ``scripts/backup_run.py``: missing/unreadable manifest, run status ``failed``,
  age above ``ALERT_BACKUP_MAX_AGE_HOURS`` (default 26) or a failed offsite copy
- source freshness: a tier-1 source whose sync clock is past its hard max age
  (age-based, any status, in ``datasources.freshness``)
- indicator feeds failing repeatedly: ``ALERT_SOURCE_FAILURES`` (default 3)
  consecutive failed runs of one feed, read from the scheduler
  (``datasources.scheduler``), which already retries with backoff
- upstream request budget (``datasources.budget``): requests refused because a
  provider's shared budget was spent, provider ``429`` responses at or above
  ``ALERT_UPSTREAM_429`` (default 3) in the last hour, or daily use at or above
  ``ALERT_UPSTREAM_DAY_PCT`` (default 90) percent of a daily cap
- ReliefWeb corpus ingest: the last run (``INGEST_STATUS_PATH``, written by
  ``scripts/daily_ingest.py``) failed, is older than ``ALERT_INGEST_MAX_AGE_HOURS``
  (default 30), or left far fewer reports in the DB than ReliefWeb listed for
  its window (coverage below the run's ``min_coverage``)

The backup rule reads ``BACKUP_MANIFEST_PATH`` (default
``/opt/reliefagent/backups/latest.json``). A missing manifest is an alert, not an
exception: the previous nightly backup is the only recovery point, so "no manifest"
means "no completed backup is known". A broken backup check must never take the
other checks (or their delivery) down with it.

The offsite rule (``backup_offsite``) reads the ``offsite_state`` block of the same
manifest: while offsite backup is enabled, an alert fires when the last successful
upload (or, if that is later, the moment offsite was enabled) is older than
``ALERT_OFFSITE_MAX_AGE_HOURS`` (default 50). A manifest without that block, or
with offsite disabled, raises no offsite alert.

Sends to ALERT_WEBHOOK_URL (Slack/Discord/generic JSON) and/or Telegram
(ALERT_TELEGRAM_BOT_TOKEN + ALERT_TELEGRAM_CHAT_ID). Cooldowns live in errors.db
(alert_state) so a persistent problem does not spam.

Usage:
    python scripts/alert_check.py                 # check + send (if configured)
    python scripts/alert_check.py --dry-run       # print alerts, no send/cooldown
    python scripts/alert_check.py --test          # send a test message
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

import config  # noqa: E402
from observability import error_tracking, store  # noqa: E402

DEFAULT_BACKUP_MANIFEST_PATH = "/opt/reliefagent/backups/latest.json"
DEFAULT_BACKUP_MAX_AGE_HOURS = 26.0


def _setting(name: str, default: str) -> str:
    """Resolve a setting from config.py, then the environment, then the default.

    The two backup keys live in config.py in new releases; reading them through
    ``getattr`` keeps alerting working on a host whose release predates them.
    """
    configured = getattr(config, name, "")
    if configured not in ("", None):
        return str(configured)
    return os.getenv(name, default)


def backup_manifest_path() -> str:
    return _setting("BACKUP_MANIFEST_PATH", DEFAULT_BACKUP_MANIFEST_PATH)


def backup_max_age_hours() -> float:
    try:
        return float(_setting("ALERT_BACKUP_MAX_AGE_HOURS", str(DEFAULT_BACKUP_MAX_AGE_HOURS)))
    except (TypeError, ValueError):
        return DEFAULT_BACKUP_MAX_AGE_HOURS


def _parse_timestamp(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        moment = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment


def _manifest_age_hours(manifest: dict) -> float | None:
    moment = _parse_timestamp(manifest.get("finished_at")) or _parse_timestamp(manifest.get("started_at"))
    if moment is None:
        return None
    return max(0.0, (datetime.now(UTC) - moment).total_seconds() / 3600.0)


def _failed_store_names(manifest: dict) -> list[str]:
    """Names of stores/artifacts that did not complete (failed or required non-ok).

    Optional artifacts that were merely skipped are not "failed stores"; entries
    that only appear in ``failures`` (e.g. ``offsite``) are included.
    """
    names: list[str] = []
    known: set[str] = set()
    for group in ("stores", "directories", "files"):
        entries = manifest.get(group)
        if not isinstance(entries, dict):
            continue
        for name, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            known.add(str(name))
            status = entry.get("status")
            if status == "failed" or (entry.get("required") and status != "ok"):
                names.append(str(name))
    failures = manifest.get("failures")
    if isinstance(failures, list):
        for item in failures:
            if not isinstance(item, dict) or not item.get("store"):
                continue
            store_name = str(item["store"])
            if store_name in known or store_name in names:
                continue
            names.append(store_name)
    return names


def _backup_alert(severity: str, title: str, detail: str) -> dict:
    return {"key": "backup", "severity": severity, "title": title, "detail": detail}


def check_source_freshness(snapshot: dict) -> list[dict]:
    """Return freshness alerts for a ``source_freshness`` snapshot (empty list = none).

    Age-based: a ``tier_1_core`` source whose sync clock is at or past its hard
    max alerts regardless of status (a ``failing`` source must not hide an old
    one). The detail lists ``<source> <age>d (max <hard max>d)``, sorted by
    source. A second ``source_freshness_blind`` alert fires when the check cannot
    see the data stores (unavailable stores, or every tier-1 source reads ``never``).
    """
    alerts: list[dict] = []
    sources = snapshot.get("sources", []) or []
    tier1 = [e for e in sources if e.get("tier") == "tier_1_core"]
    old = [
        e
        for e in tier1
        if e.get("age_s") is not None and e.get("hard_max_age_s") is not None and e["age_s"] >= e["hard_max_age_s"]
    ]
    if old:
        parts = [
            f"{e['source']} {e['age_s'] / 86400:.1f}d (max {e['hard_max_age_s'] / 86400:.1f}d)"
            for e in sorted(old, key=lambda e: e["source"])
        ]
        alerts.append(
            {
                "key": "source_freshness",
                "severity": "warning",
                "title": "Tier-1 source past hard max age",
                "detail": ", ".join(parts),
            }
        )
    blind_detail = ""
    unavailable = snapshot.get("unavailable_stores") or []
    if unavailable:
        blind_detail = "unavailable stores: " + ", ".join(sorted(unavailable))
    elif tier1 and all(e.get("status") == "never" for e in tier1):
        blind_detail = "every tier-1 source reads never — check DB_PATH / INDICATORS_DB_PATH for the alert_check cron"
    if blind_detail:
        alerts.append(
            {
                "key": "source_freshness_blind",
                "severity": "warning",
                "title": "Source freshness check cannot see the data stores",
                "detail": blind_detail,
            }
        )
    return alerts


def _env_number(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def check_source_failures(states: list[dict], threshold: int | None = None) -> dict | None:
    """Alert when a feed has failed ``threshold`` runs in a row (scheduler retries included)."""
    limit = int(threshold if threshold is not None else _env_number("ALERT_SOURCE_FAILURES", 3))
    failing = [s for s in states if int(s.get("consecutive_failures") or 0) >= max(1, limit)]
    if not failing:
        return None
    parts = [
        f"{s['name']} x{s['consecutive_failures']} (last {s.get('last_attempt_status') or '?'}, "
        f"last success {s.get('last_success_at') or 'never'})"
        for s in sorted(failing, key=lambda s: s["name"])
    ]
    return {
        "key": "source_failures",
        "severity": "warning",
        "title": "Indicator feed failing repeatedly",
        "detail": ", ".join(parts),
    }


def check_upstream_budget(
    report: dict, *, rate_limited_threshold: int | None = None, day_pct_threshold: float | None = None
) -> list[dict]:
    """Alerts for refused requests, provider 429s and near-exhausted daily caps."""
    if not report.get("available", False):
        return []
    max_429 = int(
        rate_limited_threshold if rate_limited_threshold is not None else _env_number("ALERT_UPSTREAM_429", 3)
    )
    max_pct = float(day_pct_threshold if day_pct_threshold is not None else _env_number("ALERT_UPSTREAM_DAY_PCT", 90))
    denied_parts: list[str] = []
    pushback_parts: list[str] = []
    for name, info in sorted((report.get("upstreams") or {}).items()):
        denied = info.get("denied") or {}
        if sum(denied.values()):
            lanes = ", ".join(f"{lane} {count}" for lane, count in sorted(denied.items()))
            denied_parts.append(f"{name} ({lanes})")
        over = sum((info.get("over_budget") or {}).values())
        if over:
            pushback_parts.append(f"{name} {over} request(s) over budget (observe mode, not refused)")
        limited = sum((info.get("rate_limited") or {}).values())
        if limited >= max(1, max_429):
            pushback_parts.append(f"{name} {limited}x HTTP 429")
        pct = info.get("day_used_pct")
        if pct is not None and pct >= max_pct:
            pushback_parts.append(f"{name} {pct:.0f}% of daily cap ({info.get('day_requests')}/{info.get('per_day')})")
    alerts = []
    if denied_parts:
        alerts.append(
            {
                "key": "upstream_budget_exhausted",
                "severity": "warning",
                "title": "Upstream request budget exhausted (requests refused, last hour)",
                "detail": "; ".join(denied_parts),
            }
        )
    if pushback_parts:
        alerts.append(
            {
                "key": "upstream_pushback",
                "severity": "warning",
                "title": "Upstream provider pushback",
                "detail": "; ".join(pushback_parts),
            }
        )
    return alerts


def check_backup(manifest_path: str, max_age_hours: float) -> dict | None:
    """Return an alert for an unhealthy nightly backup manifest, or None.

    Contract (audit/A03/REMEDIATION_DESIGN.md §5): alert when the manifest is
    missing, unreadable, has ``status == "failed"``, is older than
    ``max_age_hours``, or reports a failed offsite upload. The alert detail
    carries the run status, the finished_at/age, the failed store names and the
    offsite status. Never raises for missing/unreadable/invalid input.
    """
    path = Path(manifest_path)
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return _backup_alert(
            "critical",
            "Nightly backup manifest missing",
            f"no backup manifest at {path} — no completed nightly backup is known",
        )
    except OSError as exc:
        return _backup_alert(
            "critical",
            "Nightly backup manifest unreadable",
            f"cannot read {path}: {type(exc).__name__}",
        )

    try:
        manifest = json.loads(raw)
    except ValueError:
        return _backup_alert(
            "critical",
            "Nightly backup manifest unreadable",
            f"{path} is not valid JSON — the latest backup status cannot be verified",
        )
    if not isinstance(manifest, dict):
        return _backup_alert(
            "critical",
            "Nightly backup manifest unreadable",
            f"{path} does not contain a JSON object — the latest backup status cannot be verified",
        )

    status = str(manifest.get("status") or "unknown")
    age = _manifest_age_hours(manifest)
    failed = _failed_store_names(manifest)
    offsite = manifest.get("offsite")
    offsite_status = str(offsite.get("status") or "unknown") if isinstance(offsite, dict) else "unknown"

    issues: list[str] = []
    critical = False
    if status == "failed":
        issues.append("run status is failed")
        critical = True
    elif status not in {"ok", "warn"}:
        issues.append(f"unexpected run status={status}")
        critical = True
    if age is None:
        issues.append("age unknown (no parseable finished_at/started_at)")
        critical = True
    elif age > max_age_hours:
        issues.append(f"age {age:.1f} h exceeds the {max_age_hours:g} h limit")
        critical = True
    if offsite_status == "failed":
        issues.append("offsite upload failed")
    if not issues:
        return None

    finished_at = manifest.get("finished_at") or manifest.get("started_at") or "missing"
    shown = ", ".join(failed[:8])
    if len(failed) > 8:
        shown += f" (+{len(failed) - 8} more)"
    age_text = f"age {age:.1f} h" if age is not None else "age unknown"
    detail = "; ".join(
        [
            f"manifest={path}",
            f"status={status}",
            f"finished_at={finished_at} ({age_text})",
            f"failed stores: {shown or 'none'}",
            f"offsite={offsite_status}",
            f"issues: {'; '.join(issues)}",
        ]
    )

    if status == "failed":
        title = "Nightly backup failed"
    elif age is not None and age > max_age_hours:
        title = "Nightly backup stale"
    elif age is None:
        title = "Nightly backup age unknown"
    elif status not in {"ok", "warn"}:
        title = "Nightly backup status unexpected"
    else:
        title = "Offsite backup upload failed"
    return _backup_alert("critical" if critical else "warning", title, detail)


DEFAULT_OFFSITE_MAX_AGE_HOURS = 50.0


def offsite_max_age_hours() -> float:
    try:
        value = float(_setting("ALERT_OFFSITE_MAX_AGE_HOURS", str(DEFAULT_OFFSITE_MAX_AGE_HOURS)))
    except (TypeError, ValueError):
        return DEFAULT_OFFSITE_MAX_AGE_HOURS
    if not math.isfinite(value) or value <= 0:
        return DEFAULT_OFFSITE_MAX_AGE_HOURS
    return value


def check_offsite_age(manifest_path: str, max_age_hours: float, now: datetime | None = None) -> dict | None:
    """Return a warning when the offsite copy is older than ``max_age_hours``, or None.

    Applies only while ``offsite_state.enabled`` is true. The age runs from the later
    of the last successful upload and the moment offsite was enabled, so re-enabling
    after a pause does not alert on an old success. Returns None when the manifest is
    unreadable or has no ``offsite_state``; malformed values never raise.
    """
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    state = manifest.get("offsite_state") if isinstance(manifest, dict) else None
    if not isinstance(state, dict) or state.get("enabled") is not True:
        return None
    last = state.get("last_success")
    last_success = _parse_timestamp(last.get("finished_at")) if isinstance(last, dict) else None
    since = _parse_timestamp(state.get("since"))
    anchors = [moment for moment in (last_success, since) if moment is not None]
    age = None
    if anchors:
        age = max(0.0, ((now or datetime.now(UTC)) - max(anchors)).total_seconds() / 3600.0)
    if age is not None and age <= max_age_hours:
        return None
    last_text = last_success.isoformat(timespec="seconds") if last_success else "never"
    age_text = "unknown" if age is None else f"{age:.1f} h"
    return {
        "key": "backup_offsite",
        "severity": "warning",
        "title": "Offsite backup copy stale",
        "detail": f"last successful offsite upload: {last_text} (age {age_text}, limit {max_age_hours:g} h)",
    }


DEFAULT_INGEST_MAX_AGE_HOURS = 30.0


def ingest_max_age_hours() -> float:
    try:
        return float(_setting("ALERT_INGEST_MAX_AGE_HOURS", str(DEFAULT_INGEST_MAX_AGE_HOURS)))
    except ValueError:
        return DEFAULT_INGEST_MAX_AGE_HOURS


def check_ingest(status: dict, max_age_hours: float, now: datetime | None = None) -> dict | None:
    """Return an alert for an unhealthy corpus ingest status, or None.

    ``status`` is ``read_ingest_status()``. An ``unknown`` status (no file) does
    not alert: hosts that never run the ingest have no status file.
    """
    state = str(status.get("status") or "unknown")
    if state == "unknown":
        return None
    window = f"{status.get('window_from') or status.get('target_date') or '?'} → {status.get('window_to') or '?'}"
    finished = _parse_timestamp(status.get("completed_at") or status.get("started_at"))
    age = ((now or datetime.now(UTC)) - finished).total_seconds() / 3600 if finished else None

    if state == "failed":
        return {
            "key": "ingest",
            "severity": "critical",
            "title": "ReliefWeb ingest failed",
            "detail": f"window {window}; error {status.get('error_type') or 'unknown'} — the next run catches up from the high-water mark",
        }
    if age is None or age > max_age_hours:
        age_text = "unknown" if age is None else f"{age:.1f} h"
        return {
            "key": "ingest",
            "severity": "critical",
            "title": "ReliefWeb ingest stale",
            "detail": f"last run finished {status.get('completed_at') or 'never'} (age {age_text}, limit {max_age_hours:g} h)",
        }
    coverage = status.get("coverage")
    min_coverage = status.get("min_coverage")
    listed = int(status.get("listed") or 0) - int(status.get("deferred") or 0)
    if isinstance(coverage, (int, float)) and isinstance(min_coverage, (int, float)) and listed >= 20:
        if coverage < min_coverage:
            return {
                "key": "ingest_shortfall",
                "severity": "warning",
                "title": "ReliefWeb ingest shortfall",
                "detail": (
                    f"only {coverage:.0%} of {listed} listed reports are in the DB for {window} "
                    f"(threshold {min_coverage:.0%}); {status.get('errors', 0)} failed, "
                    f"{status.get('pending_retries', 0)} queued for retry, {status.get('gave_up', 0)} gave up"
                ),
            }
    return None


def collect_metrics(minutes: int = 15) -> dict:
    stats = error_tracking.window_stats(minutes=minutes)
    tools = store.tool_stats(days=1)
    calls = sum(int(t.get("calls") or 0) for t in tools)
    errors = sum(int(t.get("errors") or 0) for t in tools)
    cost = store.daily_cost_summary(days=1)
    return {
        "window_minutes": stats["window_minutes"],
        "requests": stats["requests"],
        "errors": stats["errors"],
        "error_rate": stats["error_rate"],
        "tool_calls": calls,
        "tool_errors": errors,
        "tool_error_rate": round(errors / calls, 4) if calls else 0.0,
        "daily_cost": cost["cost"],
        "top_user_cost": (cost.get("top_user") or {}).get("cost", 0.0),
        "top_user_uid": (cost.get("top_user") or {}).get("uid", ""),
    }


def check_health(url: str, timeout: int = 5) -> dict:
    if not url:
        return {"checked": False}
    try:
        resp = requests.get(url.rstrip("/") + "/api/health", timeout=timeout)
        payload = {}
        try:
            payload = resp.json()
        except ValueError:
            pass
        return {
            "checked": True,
            "status_code": resp.status_code,
            "status": payload.get("status", ""),
            "release": payload.get("release", ""),
        }
    except Exception as exc:
        return {"checked": True, "status_code": 0, "status": "unreachable", "error": str(exc)[:200]}


def evaluate(
    metrics: dict,
    health: dict,
    min_requests: int,
    error_rate: float,
    tool_rate: float,
    daily_cost_limit: float = 0.0,
    user_cost_limit: float = 0.0,
) -> list[dict]:
    alerts = []
    if metrics["requests"] >= min_requests and metrics["error_rate"] > error_rate:
        alerts.append(
            {
                "key": "5xx_rate",
                "severity": "critical",
                "title": "5xx rate above threshold",
                "detail": f"{metrics['error_rate'] * 100:.1f}% of {metrics['requests']} requests in {metrics.get('window_minutes', 15)}m",
            }
        )
    if metrics["tool_calls"] >= min_requests and metrics["tool_error_rate"] > tool_rate:
        alerts.append(
            {
                "key": "tool_error_rate",
                "severity": "warning",
                "title": "Tool error rate above threshold",
                "detail": f"{metrics['tool_error_rate'] * 100:.1f}% of {metrics['tool_calls']} tool calls (24h)",
            }
        )
    if daily_cost_limit and metrics.get("daily_cost", 0.0) > daily_cost_limit:
        alerts.append(
            {
                "key": "daily_cost",
                "severity": "warning",
                "title": "Daily LLM cost above threshold",
                "detail": f"${metrics.get('daily_cost', 0):.2f} in the last 24h (limit ${daily_cost_limit:.2f})",
            }
        )
    if user_cost_limit and metrics.get("top_user_cost", 0.0) > user_cost_limit:
        alerts.append(
            {
                "key": "user_daily_cost",
                "severity": "warning",
                "title": "Single user cost above threshold",
                "detail": f"${metrics.get('top_user_cost', 0):.2f} by user {metrics.get('top_user_uid', '')[:12]} (limit ${user_cost_limit:.2f})",
            }
        )
    if health.get("checked") and (health.get("status_code") != 200 or health.get("status") != "ok"):
        alerts.append(
            {
                "key": "health_degraded",
                "severity": "critical",
                "title": "Health check degraded",
                "detail": f"HTTP {health.get('status_code')} status={health.get('status') or '—'}",
            }
        )
    return alerts


def format_message(alerts: list[dict]) -> str:
    lines = ["Sightline alert check:"]
    for alert in alerts:
        lines.append(f"[{alert['severity'].upper()}] {alert['title']} — {alert['detail']}")
    return "\n".join(lines)


def send_message(text: str, dry_run: bool = False) -> dict:
    """Send via generic webhook and/or Telegram. Returns delivery status."""
    result = {"webhook": False, "telegram": False, "skipped": False}
    if dry_run:
        result["skipped"] = True
        return result
    if config.ALERT_WEBHOOK_URL:
        try:
            requests.post(config.ALERT_WEBHOOK_URL, json={"text": text}, timeout=10)
            result["webhook"] = True
        except Exception:
            result["webhook"] = False
    if config.ALERT_TELEGRAM_BOT_TOKEN and config.ALERT_TELEGRAM_CHAT_ID:
        try:
            requests.post(
                f"https://api.telegram.org/bot{config.ALERT_TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": config.ALERT_TELEGRAM_CHAT_ID, "text": text},
                timeout=10,
            )
            result["telegram"] = True
        except Exception:
            result["telegram"] = False
    return result


def run(dry_run: bool = False, test: bool = False, health_url: str = "", minutes: int = 15) -> dict:
    if test:
        text = "Sightline test alert — alerting is configured correctly."
        return {"test": True, "message": text, "delivery": send_message(text, dry_run=dry_run)}
    metrics = collect_metrics(minutes=minutes)
    health = check_health(health_url)
    alerts = evaluate(
        metrics,
        health,
        min_requests=config.ALERT_MIN_REQUESTS,
        error_rate=config.ALERT_5XX_RATE,
        tool_rate=config.ALERT_TOOL_ERROR_RATE,
        daily_cost_limit=config.ALERT_DAILY_COST_USD,
        user_cost_limit=config.ALERT_USER_DAILY_COST_USD,
    )
    try:
        backup_alert = check_backup(backup_manifest_path(), backup_max_age_hours())
    except Exception:  # the backup rule must never take the other alerts down
        backup_alert = _backup_alert(
            "warning",
            "Backup check error",
            "the backup manifest could not be evaluated — inspect the alert_check output",
        )
    if backup_alert:
        alerts.append(backup_alert)
    try:
        offsite_alert = check_offsite_age(backup_manifest_path(), offsite_max_age_hours())
    except Exception:  # the offsite rule must never take the other alerts down
        offsite_alert = {
            "key": "backup_offsite",
            "severity": "warning",
            "title": "Offsite backup check error",
            "detail": "the offsite backup state could not be evaluated — inspect the alert_check output",
        }
    if offsite_alert:
        alerts.append(offsite_alert)
    try:
        from datasources import freshness

        freshness_alerts = check_source_freshness(freshness.source_freshness())
    except Exception:  # the freshness rule must never take the other alerts down
        freshness_alerts = [
            {
                "key": "source_freshness",
                "severity": "warning",
                "title": "Source freshness check error",
                "detail": "the freshness snapshot could not be evaluated — inspect the alert_check output",
            }
        ]
    alerts.extend(freshness_alerts)
    try:
        from reliefweb_api.ingest_status import read_ingest_status

        ingest_alert = check_ingest(read_ingest_status(), ingest_max_age_hours())
    except Exception:  # the ingest rule must never take the other alerts down
        ingest_alert = {
            "key": "ingest",
            "severity": "warning",
            "title": "Ingest check error",
            "detail": "the ingest status could not be evaluated — inspect the alert_check output",
        }
    if ingest_alert:
        alerts.append(ingest_alert)
    try:
        from datasources import scheduler

        source_failure_alert = check_source_failures(scheduler.status())
    except Exception:  # the feed-failure rule must never take the other alerts down
        source_failure_alert = {
            "key": "source_failures",
            "severity": "warning",
            "title": "Feed failure check error",
            "detail": "the scheduler state could not be evaluated — inspect the alert_check output",
        }
    if source_failure_alert:
        alerts.append(source_failure_alert)
    try:
        from datasources import budget

        budget_alerts = check_upstream_budget(budget.usage(window_s=3600.0))
    except Exception:  # the budget rule must never take the other alerts down
        budget_alerts = []
    alerts.extend(budget_alerts)
    fired = []
    for alert in alerts:
        allowed = dry_run or error_tracking.alert_allowed(alert["key"], cooldown_seconds=config.ALERT_COOLDOWN_MIN * 60)
        if allowed:
            fired.append(alert)
    delivery = {"webhook": False, "telegram": False, "skipped": True}
    if fired and not dry_run:
        delivery = send_message(format_message(fired), dry_run=False)
    return {
        "metrics": metrics,
        "health": health,
        "backup": backup_alert,
        "backup_offsite": offsite_alert,
        "freshness": freshness_alerts,
        "ingest": ingest_alert,
        "source_failures": source_failure_alert,
        "upstream_budget": budget_alerts,
        "alerts": fired,
        "suppressed": len(alerts) - len(fired),
        "delivery": delivery,
        "dry_run": dry_run,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Sightline threshold alerts (cron-friendly)")
    ap.add_argument("--dry-run", action="store_true", help="print alerts without sending or cooldown")
    ap.add_argument("--test", action="store_true", help="send one test message")
    ap.add_argument("--health-url", default="", help="base URL to probe /api/health (optional)")
    ap.add_argument("--minutes", type=int, default=15, help="5xx window in minutes")
    args = ap.parse_args()
    report = run(dry_run=args.dry_run, test=args.test, health_url=args.health_url, minutes=args.minutes)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
