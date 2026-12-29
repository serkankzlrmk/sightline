"""
OCHA FTS (Financial Tracking Service) client — Sightline
========================================================
Two public OCHA endpoints:

1. Plan list (v2):  GET {base_url}/plan?year=YYYY&limit=300
   One unpaginated page per year. Each plan carries planVersion.code (the
   appeal code, e.g. "HSDN26"), locations[].iso3 and its requirements.
2. Plan flow (v1):  GET {v1_base_url}/fts/flow?planId=ID&groupby=cluster
   Per-plan funding. report3.fundingTotals.total is what the plan received
   (paid + commitments, pledges excluded); pledgeTotals holds pledges;
   requirements.objects holds per-cluster requirements.

Never query the flow with year=...&groupby=plan: that view nets out money
passed on outside the plan, so it understates what the plan received.

The plan list is not filtered by location. get_country_plans fetches the
year's page and matches locations[].iso3 on the client side.

Credentials are optional (FTS_CLIENT_ID and FTS_CLIENT_PASSWORD, both or
neither). The API answers 200 even for bad credentials, so a successful
response must never be logged as "authenticated".
"""

from __future__ import annotations

import logging
import math
import threading
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

NOT_SPECIFIED = "not specified"


class SimpleCache:
    """TTL-based thread-safe cache (same pattern as the other clients)."""

    def __init__(self, ttl: int = 3600, max_size: int = 200):
        self.ttl = ttl
        self.max_size = max_size
        self._cache: dict[str, tuple] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        with self._lock:
            if key in self._cache:
                value, ts = self._cache[key]
                if time.time() - ts < self.ttl:
                    return value
                del self._cache[key]
        return None

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            if len(self._cache) >= self.max_size and key not in self._cache:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = (value, time.time())


class FTSClient:
    """OCHA FTS public API client with optional HTTP Basic credentials and TTL cache."""

    BASE_URL = "https://api.hpc.tools/v2/public"
    V1_BASE_URL = "https://api.hpc.tools/v1/public"

    def __init__(
        self,
        base_url: str = "",
        timeout: float = 20.0,
        cache_ttl: int = 3600,
        rate_limit_requests: int = 30,
        rate_limit_period: float = 60.0,
        v1_base_url: str = "",
        client_id: str = "",
        client_password: str = "",
    ):
        self.base_url = base_url.rstrip("/") or self.BASE_URL
        self.v1_base_url = v1_base_url.rstrip("/") or self.V1_BASE_URL
        self.timeout = timeout
        self._cache = SimpleCache(ttl=cache_ttl, max_size=200)
        self._rl_lock = threading.Lock()
        self._rl_times: list[float] = []
        self._rl_max = max(1, rate_limit_requests)
        self._rl_period = rate_limit_period
        self._blocked_until = 0.0  # time.monotonic() deadline set by a 429 Retry-After
        client_kwargs: dict[str, Any] = {}
        if bool(client_id) != bool(client_password):
            logger.warning(
                "FTS credentials incomplete: set both FTS_CLIENT_ID and FTS_CLIENT_PASSWORD; "
                "continuing without credentials"
            )
        elif client_id:
            client_kwargs["auth"] = (client_id, client_password)
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": "Sightline/1.0 (humanitarian analytics)"},
            **client_kwargs,
        )

    def _slot_wait(self) -> float:
        """Take a call slot in the rolling window if one is free (0.0), else the seconds until one frees.

        The lock covers only this bookkeeping; nothing sleeps while it is held.
        """
        with self._rl_lock:
            now = time.time()
            self._rl_times = [t for t in self._rl_times if now - t < self._rl_period]
            if len(self._rl_times) < self._rl_max:
                self._rl_times.append(now)
                return 0.0
            return self._rl_period - (now - self._rl_times[0])

    def _rate_limit(self) -> None:
        """Block until the rolling window has a free slot, sleeping outside the lock."""
        while True:
            wait_s = self._slot_wait()
            if wait_s <= 0:
                return
            logger.info("FTS rate limit: waiting %.1fs", wait_s)
            time.sleep(max(wait_s, 0.5))

    def _blocked_failure(self) -> dict | None:
        """The rate_limit failure while a 429 Retry-After deadline is running, else None."""
        remaining = self._blocked_until - time.monotonic()
        if remaining <= 0:
            return None
        return _rate_limit_failure("FTS rate limited: waiting for Retry-After", round(remaining, 1))

    def _request(self, url: str, params: dict[str, Any], wait: bool = True) -> dict:
        """GET ``url`` and classify the outcome.

        Success: ``{"ok": True, "payload", "status_code": 200, "error_class": "", "retry_after": None}``.
        Failure: ``{"ok": False, "error", "status_code", "error_class", "retry_after"}``.

        A 429 that carries Retry-After blocks further calls until the deadline.
        While blocked, this returns a ``rate_limit`` failure without any network call.
        With ``wait=False`` a full local window also returns a ``rate_limit`` failure
        (with ``retry_after``) instead of sleeping; chat callers use this.
        """
        blocked = self._blocked_failure()
        if blocked is None:
            if wait:
                self._rate_limit()
            else:
                wait_s = self._slot_wait()
                if wait_s > 0:
                    return _rate_limit_failure("FTS local rate limit reached; retry later", round(wait_s, 1))
            # A 429 from another thread may have arrived while this one slept.
            blocked = self._blocked_failure()
        if blocked is not None:
            return blocked
        try:
            resp = self._client.get(url, params=params)
            if resp.status_code == 200:
                return {
                    "ok": True,
                    "payload": resp.json(),
                    "status_code": 200,
                    "error_class": "",
                    "retry_after": None,
                }
            retry_after = _parse_retry_after(resp.headers.get("Retry-After"))
            if resp.status_code == 429:
                error_class = "rate_limit"
                if retry_after:
                    self._blocked_until = max(self._blocked_until, time.monotonic() + retry_after)
            elif resp.status_code >= 500:
                error_class = "server"
            elif 400 <= resp.status_code < 500:
                error_class = "client"
            else:
                error_class = "unknown"
            return {
                "ok": False,
                "error": f"FTS HTTP {resp.status_code}: {resp.text[:200]}",
                "status_code": resp.status_code,
                "error_class": error_class,
                "retry_after": retry_after,
            }
        except Exception as e:  # noqa: BLE001
            name = type(e).__name__.lower()
            if "timeout" in name:
                error_class = "timeout"
            elif "json" in name or isinstance(e, ValueError):
                error_class = "parse"
            elif "connect" in name or "network" in name or isinstance(e, OSError):
                error_class = "network"
            else:
                error_class = "unknown"
            return {"ok": False, "error": str(e), "status_code": "", "error_class": error_class, "retry_after": None}

    def get_plans(self, year: int, limit: int = 300, wait: bool = True) -> dict:
        """Fetch the plan page for a year.

        The public API exposes a single unpaginated page for a year (verified
        2026-12: ``page``/``offset`` are ignored and the envelope has no cursor),
        so the returned dict is the durable page for the run ledger: response
        status and a stable ``plan_count``/``payload`` are preserved, and
        ``may_be_truncated`` is set when the page reaches ``limit`` (a caller
        must then treat the run as partial instead of silently dropping plans).

        Additive fields kept for the A04 run ledger:
        ``status_code``, ``error_class``, ``retry_after``, ``page``, ``limit``,
        ``plan_count``, ``may_be_truncated``.
        """
        cache_key = f"plans:{year}:{limit}"
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached
        outcome = self._request(f"{self.base_url}/plan", {"year": year, "limit": limit}, wait=wait)
        if outcome["ok"]:
            payload = outcome["payload"]
            data = payload.get("data") if isinstance(payload, dict) else None
            data = data if isinstance(data, list) else []
            result = {
                "ok": True,
                "data": data,
                "status_code": 200,
                "error_class": "",
                "retry_after": None,
                "page": 1,
                "limit": limit,
                "plan_count": len(data),
                "may_be_truncated": len(data) >= limit,
            }
        else:
            result = outcome
        # Only successful responses enter the full-TTL cache — caching an
        # error (transient network/HTTP/auth) would poison every retry for
        # the whole TTL window (up to 24h for UNHCR).
        if result.get("ok"):
            self._cache.set(cache_key, result)
        return result

    def get_plan_flow(self, plan_id: int, wait: bool = True) -> dict:
        """Fetch one plan's funding flow, grouped by cluster (v1 endpoint).

        Success returns ``data`` (the flow object with ``requirements`` and
        ``report1``..``report4``). A payload without a numeric
        ``report3.fundingTotals.total`` is a ``parse`` failure.
        """
        return self._plan_flow(plan_id, "cluster", "report3", f"flow:{plan_id}", wait)

    def get_plan_donors(self, plan_id: int, wait: bool = True) -> dict:
        """Fetch one plan's donors (v1 endpoint, grouped by organization).

        The source side of the flow is ``report1``. The grouping is kept apart
        from the cluster call because a combined call loses per-sector
        requirements. A payload without a numeric ``report1.fundingTotals.total``
        is a ``parse`` failure.
        """
        return self._plan_flow(plan_id, "organization", "report1", f"donors:{plan_id}", wait)

    def _plan_flow(self, plan_id: int, groupby: str, report: str, cache_key: str, wait: bool) -> dict:
        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached
        outcome = self._request(f"{self.v1_base_url}/fts/flow", {"planId": plan_id, "groupby": groupby}, wait=wait)
        if outcome["ok"]:
            data = _flow_data(outcome["payload"], report=report)
            if data is None:
                result = {
                    "ok": False,
                    "error": f"FTS flow response has no numeric {report} total",
                    "status_code": 200,
                    "error_class": "parse",
                    "retry_after": None,
                }
            else:
                result = {"ok": True, "data": data, "status_code": 200, "error_class": "", "retry_after": None}
        else:
            result = outcome
        if result.get("ok"):
            self._cache.set(cache_key, result)
        return result

    def get_country_plans(self, iso3: str, year: int, wait: bool = True) -> dict:
        """Filter the year's plans by country (iso3) on the client side.

        Plan schema: locations[] each with {id, iso3, name}. A plan matches when
        any of its locations has the requested iso3. Each match returns:
        {id, name, category, orig_requirements, revised_requirements,
        emergencies[], appeal_code, countries[]}; appeal_code is the plan
        version code (or "plan-<id>") and countries lists every location iso3.
        With no match the result is {"ok": True, "data": []}.
        """
        res = self.get_plans(year=year, limit=300, wait=wait)
        if not res.get("ok"):
            return res
        iso3 = iso3.upper()
        matched = []
        for p in res["data"]:
            locs = p.get("locations") or []
            if any((l.get("iso3") or "").upper() == iso3 for l in locs):
                pv = p.get("planVersion") or {}
                ems = p.get("emergencies") or []
                countries = sorted({(l.get("iso3") or "").upper() for l in locs if l.get("iso3")})
                matched.append(
                    {
                        "id": p.get("id"),
                        "name": pv.get("name") or pv.get("shortName") or "",
                        "category": plan_type_name(p),
                        "orig_requirements": p.get("origRequirements"),
                        "revised_requirements": p.get("revisedRequirements"),
                        "emergencies": [e.get("name", "") for e in ems[:3]],
                        "appeal_code": pv.get("code") or f"plan-{p.get('id')}",
                        "countries": countries,
                    }
                )
        return {"ok": True, "data": matched}

    def close(self) -> None:
        self._client.close()


# ── Flow summary ──────────────────────────────────────────────────────────────


def _rate_limit_failure(error: str, retry_after: float) -> dict:
    """A ``rate_limit`` failure that makes no network call."""
    return {"ok": False, "error": error, "status_code": 429, "error_class": "rate_limit", "retry_after": retry_after}


def plan_type_name(plan: dict) -> str:
    """Name of the plan's ``planType`` category ("" when absent).

    ``categories`` also carries the plan language and cluster type, in no fixed order.
    """
    for category in plan.get("categories") or []:
        if isinstance(category, dict) and category.get("group") == "planType":
            return str(category.get("name") or "")
    return ""


def summarise_flow(data: dict) -> dict:
    """Reduce one plan's flow ``data`` to received, pledged and per-sector figures.

    ``received_usd`` is report3 paid + commitments (pledges excluded) and
    ``pledged_usd`` is reported separately. Sector rows join requirements
    (revised, else original) with report3 single-funding entries by casefolded
    name; repeated names are summed on each side. Money with no sector name and
    the "Not specified" entry go to ``sectors_not_specified_usd``. Shared money
    (``sharedFundingTotal``) goes to ``sectors_shared_usd`` and is never split
    across sectors. Sectors are sorted by requirement, largest first.
    """
    data = _as_dict(data)
    report3 = _as_dict(data.get("report3"))
    funding = _as_dict(report3.get("fundingTotals"))
    pledges = _as_dict(report3.get("pledgeTotals"))

    names: dict[str, str] = {}  # casefolded key -> display name (first seen)
    required: dict[str, float | None] = {}
    received: dict[str, float] = {}
    not_specified: float | None = None
    shared: float | None = None

    for obj in _as_list(_as_dict(data.get("requirements")).get("objects")):
        obj = _as_dict(obj)
        name = _name(obj)
        if name is None or name.casefold() == NOT_SPECIFIED:
            continue
        value = obj.get("revisedRequirements")
        if not _is_number(value):
            value = obj.get("origRequirements")
        key = name.casefold()
        names.setdefault(key, name)
        if _is_number(value):
            required[key] = float(value) + (required.get(key) or 0.0)
        else:
            required.setdefault(key, None)

    for block in _as_list(funding.get("objects")):
        block = _as_dict(block)
        if block.get("type") not in (None, "Cluster"):
            continue
        if _is_number(block.get("sharedFundingTotal")):
            shared = float(block["sharedFundingTotal"]) + (shared or 0.0)
        for entry in _as_list(block.get("singleFundingObjects")):
            entry = _as_dict(entry)
            amount = entry.get("totalFunding")
            amount = float(amount) if _is_number(amount) else 0.0
            name = _name(entry)
            if name is None or name.casefold() == NOT_SPECIFIED:
                not_specified = amount + (not_specified or 0.0)
                continue
            key = name.casefold()
            names.setdefault(key, name)
            received[key] = received.get(key, 0.0) + amount

    sectors: list[dict[str, Any]] = []
    for key, name in names.items():
        requirement = required.get(key)
        sector: dict[str, Any] = {"name": name}
        if requirement is not None:
            sector["required_usd"] = requirement
        sector["received_usd"] = received.get(key, 0.0)
        if requirement is not None and requirement > 0:
            sector["coverage_pct"] = round(sector["received_usd"] / requirement * 100, 1)
        sectors.append(sector)
    sectors.sort(key=lambda s: -(s.get("required_usd") or 0.0))

    return {
        "received_usd": _number_or_none(funding.get("total")),
        "pledged_usd": _number_or_none(pledges.get("total")),
        "sectors": sectors,
        "sectors_not_specified_usd": not_specified,
        "sectors_shared_usd": shared,
    }


DONOR_TOP_N = 10


def summarise_donors(data: dict) -> dict:
    """Reduce one plan's organization flow to its donors (source side of report1).

    Only ``report1.fundingTotals.objects[]`` entries of type Organization with
    direction "source" count. Names are merged case-insensitively; "Not specified"
    or a missing name goes to ``not_specified_usd``. ``donors`` holds the top
    ``DONOR_TOP_N`` named donors with a positive amount (largest first, then by
    name). ``donor_count`` counts every named positive donor and ``others_usd``
    sums the positive named donors beyond the top list. ``shared_usd`` may be
    null or negative and is kept as reported.
    """
    report = _as_dict(_as_dict(data.get("report1")).get("fundingTotals"))
    names: dict[str, str] = {}  # casefolded key -> display name (first seen)
    amounts: dict[str, float] = {}
    not_specified: float | None = None
    shared: float | None = None

    for block in _as_list(report.get("objects")):
        block = _as_dict(block)
        if block.get("type") != "Organization" or block.get("direction") != "source":
            continue
        if _is_number(block.get("sharedFundingTotal")):
            shared = float(block["sharedFundingTotal"]) + (shared or 0.0)
        for entry in _as_list(block.get("singleFundingObjects")):
            entry = _as_dict(entry)
            amount = entry.get("totalFunding")
            amount = float(amount) if _is_number(amount) else 0.0
            name = _name(entry)
            if name is None or name.casefold() == NOT_SPECIFIED:
                not_specified = amount + (not_specified or 0.0)
                continue
            key = name.casefold()
            names.setdefault(key, name)
            amounts[key] = amounts.get(key, 0.0) + amount

    ranked = sorted(
        ((names[key], amount) for key, amount in amounts.items() if amount > 0),
        key=lambda item: (-item[1], item[0]),
    )
    return {
        "total_usd": _number_or_none(report.get("total")),
        "donors": [{"name": name, "amount_usd": amount} for name, amount in ranked[:DONOR_TOP_N]],
        "donor_count": len(ranked),
        "others_usd": sum(amount for _name_, amount in ranked[DONOR_TOP_N:]),
        "shared_usd": shared,
        "not_specified_usd": not_specified,
    }


# ── Helpers ───────────────────────────────────────────────────────────────────


def _parse_retry_after(value: Any) -> float | None:
    """Seconds from a Retry-After header (delta-seconds or HTTP date), or None."""
    if not value:
        return None
    text = str(value).strip()
    try:
        return float(text) or None
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    seconds = (when - datetime.now(UTC)).total_seconds()
    return seconds if seconds > 0 else None


def _flow_data(payload: Any, report: str = "report3") -> dict | None:
    """The flow ``data`` object when ``report`` carries a numeric total, else None."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    funding = _as_dict(_as_dict(data.get(report)).get("fundingTotals"))
    return data if _is_number(funding.get("total")) else None


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _number_or_none(value: Any) -> float | None:
    return float(value) if _is_number(value) else None


def _as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def _name(obj: dict) -> str | None:
    name = obj.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


# ── Singleton + init ──────────────────────────────────────────────────────────
_fts_client: FTSClient | None = None


def get_fts_client() -> FTSClient | None:
    return _fts_client


def init_fts_client(base_url: str = "", **kwargs: Any) -> bool:
    """Create the singleton. Any argument not passed is taken from config."""
    global _fts_client
    try:
        import config

        settings: dict[str, Any] = {
            "base_url": base_url or config.FTS_BASE_URL,
            "v1_base_url": config.FTS_V1_BASE_URL,
            "timeout": config.FTS_TIMEOUT,
            "cache_ttl": config.FTS_CACHE_TTL,
            "rate_limit_requests": config.FTS_RATE_LIMIT_REQUESTS,
            "rate_limit_period": config.FTS_RATE_LIMIT_PERIOD,
            "client_id": config.FTS_CLIENT_ID,
            "client_password": config.FTS_CLIENT_PASSWORD,
        }
        settings.update(kwargs)
        _fts_client = FTSClient(**settings)
        return True
    except Exception as e:  # noqa: BLE001
        logger.error("FTS client init failed: %s", e)
        return False
