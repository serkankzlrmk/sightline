"""IFRC GO appeals API — keyless emergency appeal and funding data."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)
BASE_URL = "https://goadmin.ifrc.org/api/v2"
UA = "SightlineBot/1.3 (+https://sightlinehumanitarian.com)"
TIMEOUT = 30.0
CACHE_TTL = 1800


class _TTLCache:
    def __init__(self, ttl: int = CACHE_TTL):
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
            if len(self._data) >= 100:
                self._data.clear()
            self._data[key] = (value, time.time() + self._ttl)


class IFRCGOClient:
    def __init__(self, base_url: str = BASE_URL, timeout: float = TIMEOUT):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._cache = _TTLCache()
        self._client = requests.Session()
        self._client.headers.update({"User-Agent": UA, "Accept": "application/json"})

    def appeals(self, *, country_iso3: str = "", keyword: str = "", limit: int = 10) -> dict:
        limit = max(1, min(int(limit or 10), 50))
        # Server-side filters that actually work: `country__iso3` and `search`.
        key = f"appeals:{country_iso3}:{keyword}:{limit}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        params: dict[str, Any] = {"limit": 200}
        if country_iso3:
            params["country__iso3"] = country_iso3.upper()
        elif keyword:
            params["search"] = keyword
        try:
            resp = self._client.get(f"{self.base_url}/appeal/", params=params, timeout=self.timeout)
            if resp.status_code != 200:
                return {"ok": False, "error": f"IFRC GO HTTP {resp.status_code}"}
            rows = (resp.json() or {}).get("results") or []
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

        iso = (country_iso3 or "").upper()
        needle = (keyword or "").lower()

        def match(row: dict) -> bool:
            country = row.get("country") or {}
            if iso and str(country.get("iso3") or "").upper() != iso:
                return False
            if needle and needle not in str(row.get("name") or "").lower():
                return False
            return True

        items = [
            {
                "aid": row.get("aid"),
                "name": (row.get("name") or "")[:200],
                "country_iso3": ((row.get("country") or {}).get("iso3") or "").upper(),
                "type": (row.get("dtype") or {}).get("name") or "",
                "start_date": (row.get("start_date") or "")[:10],
                "amount_requested_usd": row.get("amount_requested"),
                "amount_funded_usd": row.get("amount_funded"),
                "beneficiaries": row.get("num_beneficiaries"),
            }
            for row in rows
            if isinstance(row, dict) and match(row)
        ][:limit]
        result = {
            "ok": True,
            "items": items,
            "source": "IFRC GO (public appeals API)",
            "tier": "tier_1_core",
            "note": "Emergency appeals and funding; figures in USD as reported by IFRC GO.",
        }
        self._cache.set(key, result)
        return result


_client: IFRCGOClient | None = None
_lock = threading.Lock()


def init_ifrcgo_client(**kwargs) -> bool:
    global _client
    with _lock:
        _client = IFRCGOClient(**kwargs)
    return True


def get_ifrcgo_client() -> IFRCGOClient | None:
    return _client
