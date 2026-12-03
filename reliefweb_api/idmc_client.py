"""
IDMC GIDD client — official global internal-displacement figures (keyless).

The public GIDD export endpoint returns an XLSX workbook:
    sheet 1_Displacement_data: ISO3, Name, Year,
      Conflict Stock Displacement / Conflict Internal Displacements,
      Disaster Stock Displacement / Disaster Internal Displacements (+ raw variants)

IDMC is the reference dataset for IDPs (curated, annual). The export endpoint is
published on HDX and needs no key. Cached for a week (annual data); failures are
never cached.
"""

from __future__ import annotations

import io
import logging
import os
import threading
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

DEFAULT_EXPORT_URL = (
    "https://helix-tools-api.idmcdb.org/external-api/gidd/displacements/displacement-export/"
    "?release_environment=RELEASE&start_year=2008&end_year={year}&client_id=IDMCWSHSOLO009"
    "&release_environment=RELEASE"
)
UA = "SightlineBot/1.3 (+https://sightlinehumanitarian.com)"
TIMEOUT = 120.0
CACHE_TTL = 7 * 86400
SHEET = "1_Displacement_data"

# Indicator columns in the workbook (curated values, not the "(Raw)" variants).
FIELDS = {
    "conflict_idps": "Conflict Stock Displacement",
    "conflict_new_displacements": "Conflict Internal Displacements",
    "disaster_idps": "Disaster Stock Displacement",
    "disaster_new_displacements": "Disaster Internal Displacements",
}


class _TTLCache:
    def __init__(self, ttl: int = CACHE_TTL):
        self._ttl = ttl
        self._value: tuple[float, Any] | None = None
        self._lock = threading.Lock()

    def get(self) -> Any | None:
        with self._lock:
            if not self._value:
                return None
            value, expires = self._value
            if expires <= time.time():
                self._value = None
                return None
            return value

    def set(self, value: Any) -> None:
        with self._lock:
            self._value = (value, time.time() + self._ttl)


class IDMCClient:
    def __init__(self, export_url: str = "", timeout: float = TIMEOUT, cache_ttl: int = CACHE_TTL):
        self.export_url = export_url or os.getenv("IDMC_EXPORT_URL", "")
        self.timeout = timeout
        self._cache = _TTLCache(ttl=cache_ttl)
        self._client = requests.Session()
        self._client.headers.update({"User-Agent": UA})

    def _url(self) -> str:
        if self.export_url:
            return self.export_url
        return DEFAULT_EXPORT_URL.format(year=time.gmtime().tm_year)

    def fetch_rows(self) -> dict:
        cached = self._cache.get()
        if cached is not None:
            return cached
        try:
            resp = self._client.get(self._url(), timeout=self.timeout, allow_redirects=True)
            if resp.status_code != 200:
                return {"ok": False, "error": f"IDMC HTTP {resp.status_code}"}
            rows = parse_gidd_workbook(resp.content)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
        result = {"ok": True, "rows": rows, "count": len(rows)}
        self._cache.set(result)
        return result


def parse_gidd_workbook(content: bytes) -> list[dict]:
    """Parse the GIDD XLSX into one dict per (country, year) with curated figures."""
    from openpyxl import load_workbook

    workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    if SHEET not in workbook.sheetnames:
        raise ValueError(f"GIDD sheet {SHEET!r} missing (got {workbook.sheetnames})")
    sheet = workbook[SHEET]
    rows_iter = sheet.iter_rows(values_only=True)
    header = next(rows_iter, None)
    if not header:
        return []
    index = {str(name).strip(): i for i, name in enumerate(header)}
    iso_i = index.get("ISO3")
    year_i = index.get("Year")
    name_i = index.get("Name")
    if iso_i is None or year_i is None:
        raise ValueError("GIDD sheet is missing ISO3/Year columns")
    parsed: list[dict] = []
    for row in rows_iter:
        if not row:
            continue
        iso3 = str(row[iso_i] or "").strip().upper()
        try:
            year = int(row[year_i])
        except (TypeError, ValueError):
            continue
        if len(iso3) != 3:
            continue
        entry: dict = {"iso3": iso3, "year": year, "country": str(row[name_i] or "") if name_i is not None else ""}
        for key, column in FIELDS.items():
            i = index.get(column)
            if i is None or i >= len(row):
                continue
            value = row[i]
            try:
                entry[key] = float(value) if value is not None else None
            except (TypeError, ValueError):
                entry[key] = None
        parsed.append(entry)
    workbook.close()
    return parsed


_client: IDMCClient | None = None
_lock = threading.Lock()


def init_idmc_client(**kwargs) -> bool:
    global _client
    with _lock:
        _client = IDMCClient(**kwargs)
    return True


def get_idmc_client() -> IDMCClient | None:
    return _client
