"""WHO Global Health Observatory (OData) — keyless health indicators."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)
BASE_URL = "https://ghoapi.azureedge.net/api"
UA = "SightlineBot/1.3 (+https://sightlinehumanitarian.com)"
TIMEOUT = 30.0
CACHE_TTL = 86400

# A few indicators that matter for humanitarian context (WHO codes).
INDICATORS = {
    "WHOSIS_000001": "Life expectancy at birth (years)",
    "MDG_0000000001": "Under-5 mortality rate (per 1000 live births)",
    "WHS4_100": "Physicians per 10,000 population",
    "WHOSIS_000002": "Healthy life expectancy (HALE) at birth",
}


class _TTLCache:
    def __init__(self, ttl: int = CACHE_TTL, max_size: int = 200):
        self._ttl = ttl
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        with self._lock:
            hit = self._data.get(key)
            if not hit:
                return None
            value, expires = hit
            if expires <= time.time():
                self._data.pop(key, None)
                return None
            return value

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            if len(self._data) >= 200:
                self._data.clear()
            self._data[key] = (value, time.time() + self._ttl)


class WHOClient:
    def __init__(self, base_url: str = BASE_URL, timeout: float = TIMEOUT):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._cache = _TTLCache()
        self._client = requests.Session()
        self._client.headers.update({"User-Agent": UA, "Accept": "application/json"})

    def indicator_data(self, indicator: str, iso3: str = "", limit: int = 300) -> dict:
        indicator = (indicator or "WHOSIS_000001").upper()
        if indicator not in INDICATORS:
            return {"ok": False, "error": f"unsupported indicator; use one of {sorted(INDICATORS)}"}
        params: dict[str, Any] = {"$top": max(1, min(int(limit or 300), 1000))}
        if iso3:
            params["$filter"] = f"SpatialDim eq '{iso3.upper()}'"
        key = f"{indicator}:{iso3}:{limit}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self._client.get(f"{self.base_url}/{indicator}", params=params, timeout=self.timeout)
            if resp.status_code != 200:
                return {"ok": False, "error": f"WHO HTTP {resp.status_code}"}
            rows = (resp.json() or {}).get("value") or []
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        latest: dict[str, dict] = {}
        for row in rows:
            code = str(row.get("SpatialDim") or "GLOBAL").upper()
            year = int(row.get("TimeDim") or 0)
            value = row.get("NumericValue")
            if value is None or year <= 0:
                continue
            current = latest.get(code)
            if current is None or year > current["year"]:
                latest[code] = {
                    "year": year,
                    "value": round(float(value), 2),
                    "unit": row.get("Unit") or "",
                    "note": INDICATORS.get(indicator, indicator),
                }
        result = {
            "ok": True,
            "indicator": indicator,
            "label": INDICATORS.get(indicator, indicator),
            "latest": latest,
            "source": "WHO Global Health Observatory",
            "tier": "tier_2_context",
        }
        self._cache.set(key, result)
        return result


_client: WHOClient | None = None
_lock = threading.Lock()


def init_who_client(**kwargs) -> bool:
    global _client
    with _lock:
        _client = WHOClient(**kwargs)
    return True


def get_who_client() -> WHOClient | None:
    return _client
