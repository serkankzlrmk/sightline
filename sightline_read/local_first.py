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

TOOL_NAMES = ("hdx_get_idps", "hdx_get_refugees", "hdx_get_ipc_phases", "unhcr_population", "idmc_displacement")

logger = logging.getLogger(__name__)

_ISO3 = re.compile(r"^[A-Z]{3}$")
_NOTE = "Country totals from Sightline's local indicator store (tier and provenance per point)."
_DETAIL_HINT = " For breakdowns (admin areas, demographics, per-phase rows) call this tool again with detail=true."


def enabled(tool_name: str) -> bool:
    """LOCAL_FIRST_TOOLS: empty/0/off disabled; 1/all/on every tool; else a comma list."""
    raw = os.environ.get("LOCAL_FIRST_TOOLS", "").strip().lower()
    if raw in ("", "0", "off"):
        return False
    if raw in ("1", "all", "on"):
        return tool_name in TOOL_NAMES
    return tool_name in {part.strip() for part in raw.split(",")}


def _point(row: dict) -> dict:
    prov = provenance_block(row)
    return {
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
    points = [_point(row) for row in sorted(points, key=lambda r: r["indicator"])]
    if not points:
        return result

    now = now or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    # A point past its own source's hard max (an indicator that stopped updating) is dropped, not
    # carried along by a fresh sibling; the answer names it so the gap is visible.
    expired = [p["indicator"] for p in points if not _within_hard_max(p, now)]
    points = [p for p in points if p["indicator"] not in expired]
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
) -> str | None:
    """Local payload for a chat tool call, or None when the live path should run.

    Never raises: a resolver (or `accept`) error is logged and treated as "no local answer".
    """
    if not enabled(tool) or not isinstance(code, str) or not code.strip():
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
