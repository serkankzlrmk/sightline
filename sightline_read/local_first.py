"""Local-first resolver: answer chat indicator questions from the indicator store.

Read-only. Freshness is judged on the sync clock (`fetched_at`), never on the
observation date: age = now - newest fetched_at over the returned points,
compared with the TTL / hard max of the points' registry source.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime

from datasources import indicators
from datasources.provenance import _parse_utc, provenance_block
from datasources.registry import get_source

DATASETS: dict[str, tuple[str, ...]] = {
    "hdx.idps": ("hdx_idps_total", "hdx_returnees_total"),
    "hdx.refugees": ("hdx_refugees_hosted", "hdx_refugees_origin"),
    "ipc.phase3plus": ("ipc_phase3_plus_population",),
    "unhcr.population": (
        "unhcr_refugees_origin",
        "unhcr_asylum_seekers_origin",
        "unhcr_idps",
        "unhcr_returned_refugees",
        "unhcr_returned_idps",
        "unhcr_stateless",
        "unhcr_ooc",
    ),
    "idmc.displacement": (
        "idmc_idps_conflict",
        "idmc_idps_disaster",
        "idmc_new_displacements_conflict",
        "idmc_new_displacements_disaster",
    ),
}

# Registry source that owns each dataset's points.
_DATASET_SOURCES = {
    "hdx.idps": "hdx",
    "hdx.refugees": "hdx",
    "ipc.phase3plus": "ipc_hapi",
    "unhcr.population": "unhcr_population",
    "idmc.displacement": "idmc",
}

TOOL_NAMES = (
    "hdx_get_idps",
    "hdx_get_refugees",
    "hdx_get_ipc_phases",
    "unhcr_population",
    "idmc_displacement",
    "hdx_get_funding",
    "fts_get_funding_plan",
    "fts_get_funding_gap",
    "gdacs_get_alerts",
    "eonet_events",
)

logger = logging.getLogger(__name__)

_ISO3 = re.compile(r"^[A-Z]{3}$")
_NOTE = "Country totals from Sightline's local indicator store (tier and provenance per point)."
_DETAIL_HINT = " For breakdowns (admin areas, demographics, per-phase rows) call this tool again with detail=true."


_warned_values: set[str] = set()


def enabled(tool_name: str) -> bool:
    """LOCAL_FIRST_TOOLS: unset/empty/1/all/on every tool (default); 0/off disabled; else a comma list.

    A list entry that names no local-first tool (a typo such as "hdx_get_idp")
    is logged once per value instead of silently leaving the feature off.
    """
    raw = os.environ.get("LOCAL_FIRST_TOOLS", "").strip().lower()
    if raw in ("0", "off", "false", "none"):
        return False
    if raw in ("", "1", "all", "on", "true"):
        return tool_name in TOOL_NAMES
    parts = {part.strip() for part in raw.split(",") if part.strip()}
    unknown = sorted(parts - set(TOOL_NAMES))
    if unknown and raw not in _warned_values:
        _warned_values.add(raw)
        logger.warning(
            "LOCAL_FIRST_TOOLS has unrecognised value(s) %s; valid: 0/off, 1/all/on (default), or a comma list of %s",
            ", ".join(unknown),
            ", ".join(TOOL_NAMES),
        )
    return tool_name in parts


def _meta(row: dict) -> dict:
    raw = row.get("meta")
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _point(row: dict) -> dict:
    prov = provenance_block(row)
    point = {
        "indicator": row["indicator"],
        "value": row["value"],
        "unit": row.get("unit"),
        "as_of_date": row.get("as_of_date"),
        "tier": row.get("source_tier"),
        "source": prov["source"],
        "source_url": prov["source_url"],
        "reference_period": prov["reference_period"],
        "fetched_at": prov["fetched_at"],
    }
    if row.get("round"):
        point["round"] = row["round"]
        meta = _meta(row)
        label = meta.get("appeal_name") or meta.get("plan_name") or ""
        if label:
            point["label"] = str(label)[:120]
        for key in ("appeal_code", "appeal_type", "plan_id", "plan_type"):
            if meta.get(key):
                point[key] = meta[key]
    return point


def _recency(row: dict) -> tuple:
    return (row.get("as_of_date") or "", row.get("fetched_at") or "", row.get("id") or 0)


def _within_hard_max(point: dict, now: datetime) -> bool:
    spec = get_source(point["source"])
    if spec is None:
        return False
    return (now - _parse_utc(point["fetched_at"])).total_seconds() < spec.hard_max_age_s


def resolve(dataset: str, country_iso3: str, *, now: datetime | None = None) -> dict:
    """Resolve one dataset for one country from the local store (never touches the network)."""
    if dataset not in DATASETS:
        raise ValueError(f"unknown local-first dataset {dataset!r}")
    code = (country_iso3 or "").strip().upper()
    fallback = get_source(_DATASET_SOURCES[dataset])
    result = {
        "served_from": "none",
        "dataset": dataset,
        "country_iso3": code,
        "points": [],
        "freshness": {
            "fetched_at": "",
            "age_s": None,
            "ttl_s": fallback.freshness_ttl_s,
            "hard_max_age_s": fallback.hard_max_age_s,
        },
        "warnings": [],
    }
    if not _ISO3.match(code):
        return result

    points = []
    for name in DATASETS[dataset]:
        rows = indicators.latest(indicator=name, country_iso3=code)
        if rows:  # one point per indicator: newest observation, not superseded rounds
            points.append(max(rows, key=_recency))
    points.sort(key=lambda r: r["indicator"])
    points = [_point(row) for row in points]
    if not points:
        return result

    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    # A point past its own source's hard max (an indicator that stopped updating) is dropped, not
    # carried along by a fresh sibling; the answer names it so the gap is visible.
    expired = sorted({p["indicator"] for p in points if not _within_hard_max(p, now)})
    points = [p for p in points if _within_hard_max(p, now)]
    if not points:
        return result

    newest = max(points, key=lambda p: _parse_utc(p["fetched_at"]))
    spec = get_source(newest["source"])
    if spec is None:
        return result
    ttl_s, hard_s = spec.freshness_ttl_s, spec.hard_max_age_s
    age_s = max(0, int((now - _parse_utc(newest["fetched_at"])).total_seconds()))
    result["freshness"].update(fetched_at=newest["fetched_at"], age_s=age_s, ttl_s=ttl_s, hard_max_age_s=hard_s)
    if age_s >= hard_s:
        return result

    result["points"] = points
    if expired:
        result["warnings"].append(
            f"Omitted {', '.join(expired)}: local values are past their maximum age and the live source "
            "has not refreshed them."
        )
    if age_s < ttl_s:
        result["served_from"] = "local"
    else:
        result["served_from"] = "local_stale"
        result["warnings"].append(
            f"Local data is older than its {ttl_s // 3600} h freshness target (fetched {newest['fetched_at']}); "
            "a refresh is pending in the next scheduled sync."
        )
    return result


def local_payload(resolution: dict, *, tool: str, detail_hint: bool) -> str:
    """JSON tool payload; `served_from` is deliberately the first key."""
    body = {
        "served_from": resolution["served_from"],
        "tool": tool,
        "scope": "country_totals",
        "country_iso3": resolution["country_iso3"],
        "dataset": resolution["dataset"],
        "points": resolution["points"],
        "freshness": resolution["freshness"],
        "warnings": resolution["warnings"],
        "note": _NOTE + (_DETAIL_HINT if detail_hint else ""),
    }
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


def try_local(
    tool: str,
    dataset: str,
    code: str,
    *,
    detail_hint: bool,
    accept: Callable[[dict], bool] | None = None,
    force: bool = False,
) -> str | None:
    """Local payload for a chat tool call, or None when the live path should run.

    ``force`` ignores ``LOCAL_FIRST_TOOLS`` (used when the live tool is unavailable).

    Never raises: a resolver (or `accept`) error is logged and treated as "no local answer".
    """
    if not (force or enabled(tool)) or not isinstance(code, str) or not code.strip():
        return None
    try:
        res = resolve(dataset, code)
        if res["served_from"] not in ("local", "local_stale"):
            return None
        if accept is not None and not accept(res):
            return None
        return local_payload(res, tool=tool, detail_hint=detail_hint)
    except Exception as exc:
        logger.warning("local-first %s failed for %s (%s); using live path", tool, code, exc)
        return None


# ── Funding per appeal (OCHA FTS primary, HDX HAPI fallback) ────────────────

FUNDING_TOOLS = ("hdx_get_funding", "fts_get_funding_plan", "fts_get_funding_gap")
_FUNDING_NOTE = (
    "Per-appeal funding from Sightline's indicator store. OCHA FTS is the primary source; HDX HAPI fills in "
    "appeals FTS does not answer. Received is paid plus commitments, pledges are reported separately, shared "
    "and unspecified sector money is not split across sectors, and regional amounts are not the country's "
    "share. Each row names its plan year. From January to March the closing year can appear beside the new "
    "one, so rows of two plan years must not be added together. Appeals are never added together."
    + " Top donors per appeal carry their own date and are usable for 10 days; donor shares are percentages "
    "of the donor total, not of received. On a regional plan the donors describe the whole plan, not the country."
)


def funding_local(
    tool: str,
    country_code: str,
    *,
    year: int | None = None,
    force: bool = False,
    now: datetime | None = None,
) -> str | None:
    """Stored per-appeal funding for a funding chat tool, or None when the live path should run.

    ``year`` selects the reference year; without it the newest stored year is used.
    Served when at least one appeal or regional plan has a row inside its source's hard
    max age. A row past its own source's TTL makes the answer ``local_stale``. Never raises.
    """
    if tool not in FUNDING_TOOLS or not (force or enabled(tool)):
        return None
    code = (country_code or "").strip().upper()
    if not _ISO3.match(code):
        return None
    try:
        from sightline_read.indicators import _funding_window, appeal_funding

        now = now or datetime.now(UTC)
        found = appeal_funding(code, year=year, now=now)
        appeals, regional = found["appeals"], found["regional_appeals"]
        rows = [*appeals, *regional]
        if not rows:
            return None
        stale = []
        oldest: dict = {}
        for row in rows:
            fetched = _parse_utc(row["fetched_at"]) if row.get("fetched_at") else None
            spec = get_source(row.get("source") or "")
            if fetched is None or spec is None:
                continue
            ttl_s, hard_s = _funding_window(row.get("source") or "", "", row.get("year"), now)
            if not oldest or fetched < _parse_utc(oldest["fetched_at"]):
                oldest = {"fetched_at": row["fetched_at"], "ttl_s": ttl_s, "hard_s": hard_s}
            if (now - fetched).total_seconds() >= ttl_s:
                stale.append(str(row.get("appeal_code") or row.get("source")))
        warnings = []
        if stale:
            warnings.append(
                "Some figures are older than their source's freshness target: "
                + ", ".join(sorted(set(stale)))
                + ". A refresh is pending in the next scheduled sync."
            )
        freshness = {"fetched_at": "", "age_s": None, "ttl_s": None, "hard_max_age_s": None}
        if oldest:
            age_s = max(0, int((now - _parse_utc(oldest["fetched_at"])).total_seconds()))
            freshness = {
                "fetched_at": oldest["fetched_at"],
                "age_s": age_s,
                "ttl_s": oldest["ttl_s"],
                "hard_max_age_s": oldest["hard_s"],
            }
        body = {
            "served_from": "local_stale" if stale else "local",
            "tool": tool,
            "scope": "per_appeal",
            "country_iso3": code,
            "appeals": appeals,
            "regional_appeals": regional,
            "freshness": freshness,
            "warnings": warnings,
            "note": _FUNDING_NOTE,
        }
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("local-first %s failed for %s (%s); using live path", tool, code, exc)
        return None


# Tool -> (dataset, argument holding the ISO3 code) for the circuit-breaker fallback.
_FALLBACKS: dict[str, tuple[str, str]] = {
    "hdx_get_idps": ("hdx.idps", "country_code"),
    "hdx_get_refugees": ("hdx.refugees", "country_code"),
    "hdx_get_ipc_phases": ("ipc.phase3plus", "country_code"),
    "unhcr_population": ("unhcr.population", "iso3"),
    "idmc_displacement": ("idmc.displacement", "iso3"),
}
_UNAVAILABLE_NOTE = (
    " The live source is temporarily unavailable after repeated failures; these are the stored country totals."
)


def _year_arg(value) -> int | None:
    try:
        return int(value) or None
    except (TypeError, ValueError):
        return None


def unavailable_fallback(tool_name: str, args: dict | None) -> str | None:
    """Local country totals for a tool whose live source is locked out, or None.

    Applies whatever ``LOCAL_FIRST_TOOLS`` says: a stored answer with its
    freshness is better than an error while the upstream recovers.
    """
    args = args or {}
    if tool_name in FUNDING_TOOLS:
        payload = funding_local(tool_name, args.get("country_code") or "", year=_year_arg(args.get("year")), force=True)
    else:
        spec = _FALLBACKS.get(tool_name)
        if spec is None:
            return None
        dataset, arg = spec
        payload = try_local(tool_name, dataset, args.get(arg), detail_hint=False, force=True)
    if payload is None:
        return None
    body = json.loads(payload)
    body["note"] = body.get("note", "") + _UNAVAILABLE_NOTE
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))


# ── Live hazards (tier 3 telemetry) ─────────────────────────────────────────

# Tool -> live_hazards.source value and registry key (for the TTL).
_HAZARD_TOOLS = {
    "gdacs_get_alerts": ("gdacs", "gdacs"),
    "eonet_events": ("nasa_eonet", "eonet"),
}
_HAZARD_NOTE = (
    "Active events from Sightline's hazard store, refreshed hourly from the provider feed. "
    "Satellite and model alerts are early-warning signals, not verified impacts."
)


def hazards_local(
    tool: str,
    *,
    country_iso3: str = "",
    event_type: str = "",
    alert_level: str = "",
    days: int | None = None,
    limit: int = 20,
    now: datetime | None = None,
    force: bool = False,
) -> str | None:
    """Stored active hazards for a GDACS/EONET chat tool, or None to use the live feed.

    Served when the feed's last stored fetch is within its hard max age; an
    empty but fresh result is a valid answer (no active events match).
    Never raises.
    """
    if tool not in _HAZARD_TOOLS or not (force or enabled(tool)):
        return None
    store_source, registry_key = _HAZARD_TOOLS[tool]
    try:
        from datasources import hazards

        spec = get_source(registry_key)
        if spec is None or spec.hard_max_age_s <= 0:
            return None
        fetched_at = _hazard_fetched_at(store_source, registry_key)
        if not fetched_at:
            return None
        now = now or datetime.now(UTC)
        age_s = max(0, int((now - _parse_utc(fetched_at)).total_seconds()))
        if age_s >= spec.hard_max_age_s:
            return None
        rows = hazards.get_active_hazards(
            country_iso3=(country_iso3 or "").strip().upper() or None,
            source=store_source,
            limit=500,
        )
        if event_type:
            raw_type = event_type.strip()
            wanted = (
                hazards._GDACS_TYPE_MAP.get(raw_type.upper())
                or hazards._EONET_CAT_MAP.get(raw_type)
                or raw_type.lower()
            )
            rows = [r for r in rows if str(r.get("hazard_type") or "").lower() == wanted]
        if alert_level:
            level = alert_level.strip().lower()
            rows = [r for r in rows if str(r.get("severity") or "").lower() == level]
        if days:
            cutoff = now.timestamp() - int(days) * 86400
            rows = [r for r in rows if _event_ts(r) is None or _event_ts(r) >= cutoff]
        cap = max(1, min(int(limit or 20), 50))
        events = [
            {
                key: row.get(key)
                for key in (
                    "event_key",
                    "title",
                    "hazard_type",
                    "severity",
                    "country_iso3",
                    "country_name",
                    "event_date",
                    "lat",
                    "lng",
                    "url",
                )
                if row.get(key) not in (None, "")
            }
            for row in rows[:cap]
        ]
        warnings = []
        if age_s >= spec.freshness_ttl_s:
            warnings.append(
                f"Stored events are older than the {spec.freshness_ttl_s // 3600} h freshness target "
                f"(fetched {fetched_at}); the hourly refresh may be failing."
            )
        body = {
            "served_from": "local" if age_s < spec.freshness_ttl_s else "local_stale",
            "tool": tool,
            "source": store_source,
            "source_tier": "tier_3_telemetry",
            "filters": {
                "country_iso3": (country_iso3 or "").upper() or "all",
                "event_type": event_type or "all",
                "alert_level": alert_level or "all",
                "days": days,
            },
            "count": len(events),
            "total_matching": len(rows),
            "events": events,
            "freshness": {
                "fetched_at": fetched_at,
                "age_s": age_s,
                "ttl_s": spec.freshness_ttl_s,
                "hard_max_age_s": spec.hard_max_age_s,
            },
            "warnings": warnings,
            "note": _HAZARD_NOTE,
        }
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("local-first %s failed (%s); using live feed", tool, exc)
        return None


def _hazard_fetched_at(store_source: str, registry_key: str) -> str:
    """Newest successful check of the feed: stored rows or an `empty` ledger run."""
    from datasources import source_runs

    conn = indicators.connect()
    try:
        row = conn.execute("SELECT MAX(fetched_at) FROM live_hazards WHERE source=?", (store_source,)).fetchone()
        stored = (row[0] if row else "") or ""
    except Exception:  # noqa: BLE001 — table missing on a fresh store
        stored = ""
    finally:
        conn.close()
    try:
        ledger = (source_runs.source_state(registry_key) or {}).get("last_success_at") or ""
    except Exception:  # noqa: BLE001
        ledger = ""
    candidates = [value for value in (stored, ledger) if value]
    if not candidates:
        return ""
    return max(candidates, key=_parse_utc)


def _event_ts(row: dict) -> float | None:
    raw = row.get("event_date") or ""
    if not raw:
        return None
    try:
        return _parse_utc(str(raw)).timestamp()
    except (TypeError, ValueError):
        return None
