"""
IMF DataMapper client — macro time series (GDP growth, GDP, inflation).

Owner brief: tier_2_context. Used for shock context and economic baselines;
never as a headline crisis figure.

API: https://www.imf.org/external/datamapper/api/v1/{indicator}/{ISO3}
No key. Cached 24 h (annual data); failures are not cached.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any

import requests

from config import IMF_BASE_URL, IMF_CACHE_TTL, IMF_TIMEOUT

logger = logging.getLogger(__name__)

INDICATORS = {
    "NGDP_RPCH": "Real GDP growth (annual %)",
    "NGDPD": "GDP, current prices (USD billions)",
    "PCPIPCH": "Inflation, average consumer prices (annual %)",
    "LP": "Population (millions)",
}


class _TTLCache:
    def __init__(self, ttl: int = 86400, max_size: int = 500):
        self._ttl = ttl
        self._max = max_size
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
            if len(self._data) >= self._max:
                self._data.clear()
            self._data[key] = (value, time.time() + self._ttl)


class IMFClient:
    BASE_URL = IMF_BASE_URL

    def __init__(self, base_url: str = "", timeout: float | None = None, cache_ttl: int = 0):
        self.base_url = (base_url or self.BASE_URL).rstrip("/")
        self.timeout = timeout or IMF_TIMEOUT
        self._cache = _TTLCache(ttl=cache_ttl or IMF_CACHE_TTL)
        self._client = requests.Session()
        self._client.headers.update({"User-Agent": "SightlineBot/1.3 (+https://sightlinehumanitarian.com)"})

    def indicator_series(self, indicator: str, iso3: str) -> dict:
        indicator = (indicator or "NGDP_RPCH").upper()
        iso3 = (iso3 or "").upper()
        if indicator not in INDICATORS:
            return {"ok": False, "error": f"unsupported indicator; use one of {sorted(INDICATORS)}"}
        if len(iso3) != 3:
            return {"ok": False, "error": "iso3 must be a 3-letter country code"}
        key = f"{indicator}:{iso3}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self._client.get(f"{self.base_url}/{indicator}/{iso3}", timeout=self.timeout)
            if resp.status_code != 200:
                return {"ok": False, "error": f"IMF HTTP {resp.status_code}"}
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        values = ((data or {}).get("values") or {}).get(indicator, {}).get(iso3, {})
        series = {year: value for year, value in sorted(values.items()) if value is not None}
        # DataMapper mixes history with projections. Never present a projection as
        # an observed value: split at the current year and label the future part.
        current_year = str(datetime.now(UTC).year)
        actual = {y: v for y, v in series.items() if y <= current_year}
        projected = {y: v for y, v in series.items() if y > current_year}
        result = {
            "ok": True,
            "indicator": indicator,
            "label": INDICATORS[indicator],
            "iso3": iso3,
            "series": series,
            "latest": _latest(actual),
            "projections": projected,
            "projection_note": (
                "Years after the current year are IMF projections, not observed data — label them as forecasts."
            ),
            "source": "IMF DataMapper",
            "tier": "tier_2_context",
        }
        self._cache.set(key, result)
        return result


def _latest(series: dict) -> dict | None:
    for year in sorted(series, reverse=True):
        return {"year": year, "value": series[year]}
    return None


_client: IMFClient | None = None
_lock = threading.Lock()


def init_imf_client(**kwargs) -> bool:
    global _client
    with _lock:
        _client = IMFClient(**kwargs)
    return True


def get_imf_client() -> IMFClient | None:
    return _client
