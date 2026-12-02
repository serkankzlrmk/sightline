"""
UNHCR Refugee Data Finder population API client — keyless displacement series.

Unlike the UNHCR API-key client, this public endpoint answers without a key:
    https://api.unhcr.org/population/v1/population/?year=2024&coo_iso=UKR
Fields per row: refugees, asylum_seekers, idps, returned_refugees,
returned_idps, stateless, ooc and more, by country of origin (coo) and asylum
(coa). Used to fill displacement gaps where IOM DTM or HDX are silent.

No key. Cached for 24 h; failures are never cached.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

BASE_URL = "https://api.unhcr.org/population/v1/population/"
UA = "SightlineBot/1.3 (+https://sightlinehumanitarian.com)"
TIMEOUT = 30.0
CACHE_TTL = 86400


class _TTLCache:
    def __init__(self, ttl: int = CACHE_TTL, max_size: int = 300):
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


class UNHCRPopulationClient:
    def __init__(self, base_url: str = BASE_URL, timeout: float = TIMEOUT, cache_ttl: int = CACHE_TTL):
        self.base_url = base_url
        self.timeout = timeout
        self._cache = _TTLCache(ttl=cache_ttl)
        self._client = requests.Session()
        self._client.headers.update({"User-Agent": UA, "Accept": "application/json"})

    def _get(self, params: dict) -> dict:
        key = str(sorted(params.items()))
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self._client.get(self.base_url, params=params, timeout=self.timeout)
            if resp.status_code != 200:
                return {"ok": False, "error": f"UNHCR HTTP {resp.status_code}"}
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        result = {"ok": True, "data": data}
        self._cache.set(key, result)
        return result

    def population(
        self,
        *,
        year: int | None = None,
        coo_iso: str = "",
        coa_iso: str = "",
        limit: int = 100,
        page: int = 1,
    ) -> dict:
        # The public endpoint filters with `coo`/`coa` (not coo_iso) and needs a
        # year; without a year it returns every year ascending.
        params: dict[str, Any] = {"limit": max(1, min(int(limit or 100), 500)), "page": max(1, int(page or 1))}
        if year:
            params["year"] = int(year)
        if coo_iso:
            params["coo"] = coo_iso.upper()
        if coa_iso:
            params["coa"] = coa_iso.upper()
        result = self._get(params)
        if not result.get("ok"):
            return result
        items = (result["data"] or {}).get("items") or []
        return {
            "ok": True,
            "items": items,
            "page": (result["data"] or {}).get("page"),
            "max_pages": (result["data"] or {}).get("maxPages"),
            "source": "UNHCR Refugee Data Finder (public population API)",
            "tier": "tier_1_core",
            "note": "Official UNHCR figures; prefer the latest year with data.",
        }


_client: UNHCRPopulationClient | None = None
_lock = threading.Lock()


def init_unhcr_population_client(**kwargs) -> bool:
    global _client
    with _lock:
        _client = UNHCRPopulationClient(**kwargs)
    return True


def get_unhcr_population_client() -> UNHCRPopulationClient | None:
    return _client
