"""
NASA EONET v3 client — natural events (wildfires, storms, volcanoes, floods...).

Owner brief: tier_3 telemetry. These are satellite-derived event detections:
useful as early-warning signals, never as verified impact figures. Tools must
label them "awaiting field verification".

API: https://eonet.gsfc.nasa.gov/api/v3/events?status=open&category=wildfires
No key. Cached for 15 minutes; failures are not cached.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from config import EONET_BASE_URL, EONET_CACHE_TTL, EONET_TIMEOUT

logger = logging.getLogger(__name__)

TIER_NOTE = (
    "EONET events are satellite-derived detections (tier_3 telemetry). Present them as "
    "early-warning signals labelled 'awaiting field verification' — never as verified "
    "casualties, damage or displacement figures."
)


class _TTLCache:
    def __init__(self, ttl: int = 900, max_size: int = 300):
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


class EONETClient:
    BASE_URL = EONET_BASE_URL

    def __init__(self, base_url: str = "", timeout: float | None = None, cache_ttl: int = 0):
        self.base_url = (base_url or self.BASE_URL).rstrip("/")
        self.timeout = timeout or EONET_TIMEOUT
        self._cache = _TTLCache(ttl=cache_ttl or EONET_CACHE_TTL)
        self._client = requests.Session()
        self._client.headers.update({"User-Agent": "SightlineBot/1.3 (+https://sightlinehumanitarian.com)"})

    def _get(self, path: str, params: dict | None = None) -> dict:
        key = f"{path}:{sorted((params or {}).items())}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self._client.get(f"{self.base_url}{path}", params=params, timeout=self.timeout)
            if resp.status_code != 200:
                return {"ok": False, "error": f"EONET HTTP {resp.status_code}"}
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        result = {"ok": True, "data": data}
        self._cache.set(key, result)
        return result

    def get_events(
        self,
        *,
        category: str = "",
        days: int = 30,
        status: str = "open",
        limit: int = 20,
    ) -> dict:
        params: dict[str, Any] = {"status": status, "limit": max(1, min(int(limit or 20), 50))}
        if category:
            params["category"] = category
        if days:
            params["days"] = max(1, min(int(days), 365))
        result = self._get("/events", params)
        if not result.get("ok"):
            return result
        events = []
        for event in (result["data"] or {}).get("events") or []:
            geometries = event.get("geometry") or []
            last = geometries[-1] if geometries else {}
            coords = last.get("coordinates")
            events.append(
                {
                    "id": event.get("id"),
                    "title": event.get("title"),
                    "categories": [c.get("title") for c in event.get("categories") or []],
                    "date": (last.get("date") or "")[:10],
                    "coordinates": coords,
                    "source": "NASA EONET",
                    "magnitude": (last.get("magnitudeValue"), last.get("magnitudeUnit")),
                    "tier": "tier_3_telemetry",
                }
            )
        return {"ok": True, "events": events, "count": len(events), "note": TIER_NOTE}


_client: EONETClient | None = None
_lock = threading.Lock()


def init_eonet_client(**kwargs) -> bool:
    global _client
    with _lock:
        _client = EONETClient(**kwargs)
    return True


def get_eonet_client() -> EONETClient | None:
    return _client
