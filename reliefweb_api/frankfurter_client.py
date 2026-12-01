"""
Frankfurter FX client — keyless exchange rates (ECB reference data).

Owner brief: FX conversion for MPCA purchasing-power and local procurement
analysis. Tier: tier_1_core (central-bank reference rates), measure: rate.

API: https://api.frankfurter.dev/v1/latest?base=USD&symbols=EUR,TRY
No key. Cached for an hour (ECB updates once per working day); failures are
never cached.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

import requests

from config import FRANKFURTER_BASE_URL, FRANKFURTER_CACHE_TTL, FRANKFURTER_TIMEOUT

logger = logging.getLogger(__name__)


class _TTLCache:
    def __init__(self, ttl: int = 3600, max_size: int = 500):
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


class FrankfurterClient:
    BASE_URL = FRANKFURTER_BASE_URL

    def __init__(self, base_url: str = "", timeout: float | None = None, cache_ttl: int = 0):
        self.base_url = (base_url or self.BASE_URL).rstrip("/")
        self.timeout = timeout or FRANKFURTER_TIMEOUT
        self._cache = _TTLCache(ttl=cache_ttl or FRANKFURTER_CACHE_TTL)
        self._client = requests.Session()
        self._client.headers.update({"User-Agent": "SightlineBot/1.3 (+https://sightlinehumanitarian.com)"})

    def _cached_get(self, path: str, params: dict | None = None) -> dict:
        key = f"{path}:{sorted((params or {}).items())}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self._client.get(f"{self.base_url}{path}", params=params, timeout=self.timeout)
            if resp.status_code != 200:
                return {"ok": False, "error": f"Frankfurter HTTP {resp.status_code}"}
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        result = {"ok": True, "data": data}
        self._cache.set(key, result)  # only successful responses are cached
        return result

    def latest(self, base: str = "USD", symbols: list[str] | None = None) -> dict:
        base = (base or "USD").upper()
        params = {"base": base}
        if symbols:
            params["symbols"] = ",".join(s.upper() for s in symbols)
        return self._cached_get("/latest", params)

    def rate(self, base: str, quote: str) -> dict:
        result = self.latest(base, [quote])
        rates = (result.get("data") or {}).get("rates") or {} if result.get("ok") else {}
        value = rates.get((quote or "").upper())
        if value is not None:
            return {
                "ok": True,
                "base": (base or "").upper(),
                "quote": (quote or "").upper(),
                "rate": float(value),
                "date": result["data"].get("date", ""),
                "source": "Frankfurter (ECB reference)",
                "tier": "tier_1_core",
            }
        # ECB reference covers ~30 currencies; humanitarian currencies (SDG, SOS,
        # AFN, …) are not in it. Fall back to a keyless aggregated feed and label
        # the result honestly (it is reference-grade, not ECB).
        return self._fallback_rate(base, quote)

    def _fallback_rate(self, base: str, quote: str) -> dict:
        base = (base or "USD").upper()
        quote = (quote or "").upper()
        key = f"fallback:{base}:{quote}"
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        try:
            resp = self._client.get(f"https://open.er-api.com/v6/latest/{base}", timeout=self.timeout)
            if resp.status_code != 200:
                return {"ok": False, "error": f"no ECB rate for {base}->{quote} and fallback HTTP {resp.status_code}"}
            data = resp.json()
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"no ECB rate for {base}->{quote}; fallback failed: {exc}"}
        value = (data.get("rates") or {}).get(quote)
        if value is None:
            return {"ok": False, "error": f"no rate for {base}->{quote}"}
        payload = {
            "ok": True,
            "base": base,
            "quote": quote,
            "rate": float(value),
            "date": (data.get("time_last_update_utc") or "")[:16],
            "source": "open.er-api (aggregated reference; ECB does not cover this currency)",
            "tier": "tier_2_context",
            "note": "Aggregated reference rate — prefer ECB values where available and state the source when quoting.",
        }
        self._cache.set(key, payload)
        return payload


_client: FrankfurterClient | None = None
_lock = threading.Lock()


def init_frankfurter_client(**kwargs) -> bool:
    global _client
    with _lock:
        _client = FrankfurterClient(**kwargs)
    return True


def get_frankfurter_client() -> FrankfurterClient | None:
    return _client
