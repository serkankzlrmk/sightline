"""
datasources/hazards.py — Keyless live hazard & climate event store (GDACS + NASA EONET + USGS).

Stores active global disaster and climate events in `indicators.db` (`live_hazards`
table) so the Country Map, Chat agent, and MCP server all read the exact same
verified, cached SQLite snapshot in milliseconds without hammering upstream APIs.

All three feeds are 100% keyless and free:
  - GDACS RSS (`https://www.gdacs.org/xml/rss.xml`): Red / Orange / Green disasters
  - NASA EONET v3 (`https://eonet.gsfc.nasa.gov/api/v3/events`): live climate & natural events
  - USGS Earthquake GeoJSON (`https://earthquake.usgs.gov/fdsnws/event/1/query`): M5.0+ quakes

Every stored row carries `source_tier = "tier_3_telemetry"` (live operational
signals — awaiting field verification), never blended with Tier-1 core counts.

CLI:
    python -m datasources.hazards --refresh
"""

from __future__ import annotations

import argparse
import functools
import logging
import math
import os
import re
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

import datasources.indicators as _ind

logger = logging.getLogger(__name__)

_SEVERITY_RANK = {"Red": 0, "Orange": 1, "Green": 2}

_EONET_URL = "https://eonet.gsfc.nasa.gov/api/v3/events"
_USGS_URL = "https://earthquake.usgs.gov/fdsnws/event/1/query"
_EMSC_URL = "https://www.seismicportal.eu/fdsnws/event/1/query"
_CEMS_URL = "https://rapidmapping.emergency.copernicus.eu/backend/dashboard-api/public-activations-info/"

_GDACS_TYPE_MAP = {
    "EQ": "earthquake",
    "FL": "flood",
    "TC": "cyclone",
    "WF": "wildfire",
    "VO": "volcano",
    "DR": "drought",
}

_EONET_CAT_MAP = {
    "wildfires": "wildfire",
    "severeStorms": "severe_storm",
    "floods": "flood",
    "drought": "drought",
    "volcanoes": "volcano",
    "earthquakes": "earthquake",
    "tempExtremes": "extreme_temperature",
    "dustHaze": "dust_storm",
    "landslides": "landslide",
}


def _ensure_hazards_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS live_hazards (
            event_key    TEXT PRIMARY KEY,
            source       TEXT NOT NULL,
            source_tier  TEXT NOT NULL DEFAULT 'tier_3_telemetry',
            hazard_type  TEXT NOT NULL,
            severity     TEXT NOT NULL,
            country_iso3 TEXT NOT NULL DEFAULT '',
            country_name TEXT NOT NULL DEFAULT '',
            lat          REAL,
            lng          REAL,
            title        TEXT NOT NULL,
            url          TEXT NOT NULL DEFAULT '',
            event_date   TEXT NOT NULL DEFAULT '',
            expires_at   TEXT NOT NULL DEFAULT '',
            fetched_at   TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_live_hazards_iso3 ON live_hazards(country_iso3)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_live_hazards_expires ON live_hazards(expires_at)")
    conn.commit()


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _match_country_by_coords(lat: float | None, lng: float | None, max_km: float = 500.0) -> tuple[str, str]:
    """Return `(country_name, iso3)` for the nearest monitored country within `max_km`."""
    if lat is None or lng is None:
        return "", ""
    try:
        from sitrep.countries import _COUNTRY_TO_ISO3, COUNTRY_COORDS
    except Exception:  # noqa: BLE001
        return "", ""

    best_name = ""
    best_dist = max_km
    for name, coords in COUNTRY_COORDS.items():
        clat, clng = coords.get("lat"), coords.get("lng")
        if clat is None or clng is None:
            continue
        d = _haversine_km(lat, lng, float(clat), float(clng))
        if d < best_dist:
            best_dist = d
            best_name = name
    if not best_name:
        return "", ""
    return best_name, _COUNTRY_TO_ISO3.get(best_name, "")


# Place names that contain a country's name but lie elsewhere: mapped to the right
# country, or to None when they belong to no single country.
_PLACE_OVERRIDES: tuple[tuple[re.Pattern[str], str | None], ...] = tuple(
    (re.compile(rf"(?<![^\W\d_])(?:{pattern})(?![^\W\d_])", re.IGNORECASE), name)
    for pattern, name in (
        (r"P\.\s?N\.\s?G\.?|New Ireland|New Guinea(?!.*Indonesia)", "Papua New Guinea"),
        (r"D\.?\s?R\.? Congo", "Democratic Republic of the Congo"),
        (r"Northern Ireland", "United Kingdom"),
        (r"South Georgia|(?:South|East) China Sea|Chile Rise|Gulf of Mexico|Sea of Japan", None),
    )
)
_US_STATES = (
    "Alabama|Alaska|Arizona|Arkansas|California|Colorado|Connecticut|Delaware|Florida|Hawaii|Idaho|Illinois|"
    "Indiana|Iowa|Kansas|Kentucky|Louisiana|Maine|Maryland|Massachusetts|Michigan|Minnesota|Mississippi|Missouri|"
    "Montana|Nebraska|Nevada|New Hampshire|New Jersey|New Mexico|New York|North Carolina|North Dakota|Ohio|"
    "Oklahoma|Oregon|Pennsylvania|Rhode Island|South Carolina|South Dakota|Tennessee|Texas|Utah|Vermont|Virginia|"
    "Washington|West Virginia|Wisconsin|Wyoming"
)
_US_STATE_SUFFIX = re.compile(rf"(?:^|,\s*)(?:{_US_STATES})$", re.IGNORECASE)
_GEORGIA_SUFFIX = re.compile(r",\s*Georgia$", re.IGNORECASE)


def _country_in_text(text: str, lng: float | None) -> tuple[str, str]:
    """`(country_name, iso3)` for a country named in free text such as "10 km S of Suva, Fiji"."""
    from sitrep.countries import country_to_iso3

    # ", Georgia" is the US state only when the event lies in the Americas.
    if _US_STATE_SUFFIX.search(text) or (lng is not None and lng < -30 and _GEORGIA_SUFFIX.search(text)):
        return "United States", "USA"
    for pattern, name in _PLACE_OVERRIDES:
        if not pattern.search(text):
            continue
        if name:
            return name, country_to_iso3(name)
        text = pattern.sub(" ", text)
    for pattern, name, code in _country_name_patterns():
        if pattern.search(text):
            return name, code
    return "", ""


@functools.cache
def _country_name_patterns() -> tuple[tuple[re.Pattern[str], str, str], ...]:
    """`(pattern, name, iso3)` for every mapped country, longest name first.

    A match needs a non-letter on both sides, so "Oman" does not match inside
    "Romania", "Niger" not inside "Nigeria", and "Samoa" not inside "American Samoa".
    """
    from sitrep.countries import _COUNTRY_TO_ISO3

    ordered = sorted(_COUNTRY_TO_ISO3.items(), key=lambda item: len(item[0]), reverse=True)
    return tuple(
        (
            # An abbreviation ("CAR") matches in capitals only, so the word "car" does not.
            re.compile(rf"(?<![^\W\d_]){re.escape(cname)}(?![^\W\d_])", 0 if cname.isupper() else re.IGNORECASE),
            cname,
            code,
        )
        for cname, code in ordered
    )


def _resolve_country(name: str, iso3: str, lat: float | None, lng: float | None) -> tuple[str, str]:
    """Resolve `(country_name, iso3)` using explicit name/iso3 first, then coordinate fallback."""
    clean_iso = (iso3 or "").strip().upper()
    clean_name = (name or "").strip()
    try:
        from sitrep.countries import _COUNTRY_TO_ISO3, country_to_iso3

        if clean_name and len(clean_iso) != 3:
            clean_iso = country_to_iso3(clean_name)
            if not clean_iso:
                found_name, clean_iso = _country_in_text(clean_name, lng)
                clean_name = found_name or clean_name
        elif len(clean_iso) == 3 and not clean_name:
            clean_name = next((n for n, code in _COUNTRY_TO_ISO3.items() if code == clean_iso), "")
    except Exception:  # noqa: BLE001
        pass

    if not clean_iso and lat is not None and lng is not None:
        matched_name, matched_iso = _match_country_by_coords(lat, lng)
        if matched_iso:
            clean_name = clean_name or matched_name
            clean_iso = matched_iso
    return clean_name, clean_iso


class HazardFetchError(RuntimeError):
    """An upstream hazard feed could not be fetched (as opposed to returning zero events)."""


def _feed_date(value: Any) -> str:
    """YYYY-MM-DD from an RSS (RFC 822) or ISO 8601 date string; '' when unparseable."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime

        return parsedate_to_datetime(raw).date().isoformat()
    except (TypeError, ValueError, IndexError):
        return ""


def fetch_gdacs_hazards(now: datetime | None = None) -> list[dict[str, Any]]:
    """Fetch active GDACS alerts (keyless RSS) and normalize to `live_hazards` rows."""
    from reliefweb_api.gdacs_client import GDACSClient

    ts = now or datetime.now(UTC)
    fetched_at = ts.isoformat()
    default_expiry = (ts + timedelta(days=10)).isoformat()

    client = GDACSClient.from_env()
    try:
        alerts = client.fetch_alerts_strict()
    except Exception as exc:  # noqa: BLE001
        raise HazardFetchError(f"GDACS fetch failed: {type(exc).__name__}: {exc}") from exc

    rows: list[dict[str, Any]] = []
    for item in alerts[:100]:
        ev_id = str(item.get("event_id") or item.get("guid") or item.get("title") or "").strip()
        if not ev_id:
            continue
        sev = str(item.get("alert_level") or "Green").strip().capitalize()
        if sev not in _SEVERITY_RANK:
            sev = "Green"
        lat = item.get("latitude", item.get("lat"))
        lng = item.get("longitude", item.get("lng"))
        try:
            lat = float(lat) if lat is not None and lat != "" else None
            lng = float(lng) if lng is not None and lng != "" else None
        except (TypeError, ValueError):
            lat, lng = None, None
        cname, iso3 = _resolve_country(str(item.get("country") or ""), str(item.get("iso3") or ""), lat, lng)
        ev_type = _GDACS_TYPE_MAP.get(str(item.get("event_type") or "").upper(), "other")
        ev_date = _feed_date(item.get("from_date")) or _feed_date(item.get("pub_date")) or ts.date().isoformat()
        to_date = _feed_date(item.get("to_date"))
        expires = f"{to_date}T23:59:59+00:00" if to_date else default_expiry
        rows.append(
            {
                "event_key": f"gdacs:{ev_type}:{ev_id}",
                "source": "gdacs",
                "source_tier": "tier_3_telemetry",
                "hazard_type": ev_type,
                "severity": sev,
                "country_iso3": iso3,
                "country_name": cname,
                "lat": lat,
                "lng": lng,
                "title": str(item.get("title") or f"GDACS {ev_type} alert")[:240],
                "url": str(item.get("url") or item.get("link") or ""),
                "event_date": ev_date,
                "expires_at": expires,
                "fetched_at": fetched_at,
            }
        )
    return rows


def fetch_eonet_hazards(days: int = 14, limit: int = 80, now: datetime | None = None) -> list[dict[str, Any]]:
    """Fetch open global climate/natural events from NASA EONET v3 (keyless)."""
    ts = now or datetime.now(UTC)
    fetched_at = ts.isoformat()
    expires = (ts + timedelta(days=7)).isoformat()

    try:
        resp = httpx.get(_EONET_URL, params={"status": "open", "days": days, "limit": limit}, timeout=15.0)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise HazardFetchError(f"NASA EONET fetch failed: {type(exc).__name__}: {exc}") from exc

    rows: list[dict[str, Any]] = []
    for ev in payload.get("events", []) or []:
        ev_id = str(ev.get("id") or "").strip()
        if not ev_id:
            continue
        cats = ev.get("categories") or []
        cat_id = str(cats[0].get("id") or "") if cats else ""
        hz_type = _EONET_CAT_MAP.get(cat_id, "other")
        geoms = ev.get("geometry") or []
        latest_g = geoms[-1] if geoms else {}
        coords = latest_g.get("coordinates") or []
        lat = lng = None
        if isinstance(coords, list) and len(coords) >= 2 and isinstance(coords[0], (int, float)):
            lng, lat = float(coords[0]), float(coords[1])
        title = str(ev.get("title") or f"EONET {hz_type}")[:240]
        cname, iso3 = _resolve_country(title, "", lat, lng)
        ev_date = str(latest_g.get("date") or ts.date().isoformat())[:10]
        sources = ev.get("sources") or []
        url = str(sources[0].get("url") or ev.get("link") or "") if sources else str(ev.get("link") or "")
        # EONET open severe storms/floods/droughts map to Orange; routine wildfires/volcanoes to Green
        sev = "Orange" if hz_type in {"severe_storm", "flood", "drought", "extreme_temperature"} else "Green"
        rows.append(
            {
                "event_key": f"nasa_eonet:{ev_id}",
                "source": "nasa_eonet",
                "source_tier": "tier_3_telemetry",
                "hazard_type": hz_type,
                "severity": sev,
                "country_iso3": iso3,
                "country_name": cname,
                "lat": lat,
                "lng": lng,
                "title": title,
                "url": url,
                "event_date": ev_date,
                "expires_at": expires,
                "fetched_at": fetched_at,
            }
        )
    return rows


def fetch_usgs_earthquakes(
    days: int = 7, min_magnitude: float = 5.0, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Fetch recent M5.0+ global earthquakes from USGS GeoJSON API (keyless)."""
    ts = now or datetime.now(UTC)
    fetched_at = ts.isoformat()
    start = (ts - timedelta(days=days)).strftime("%Y-%m-%d")
    expires = (ts + timedelta(days=7)).isoformat()

    try:
        resp = httpx.get(
            _USGS_URL,
            params={"format": "geojson", "starttime": start, "minmagnitude": min_magnitude, "limit": 50},
            timeout=15.0,
        )
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise HazardFetchError(f"USGS earthquake fetch failed: {type(exc).__name__}: {exc}") from exc

    rows: list[dict[str, Any]] = []
    for feat in payload.get("features", []) or []:
        fid = str(feat.get("id") or "").strip()
        if not fid:
            continue
        props = feat.get("properties") or {}
        mag = float(props.get("mag") or 0.0)
        sev = "Red" if mag >= 6.5 else ("Orange" if mag >= 5.5 else "Green")
        coords = (feat.get("geometry") or {}).get("coordinates") or []
        lng = float(coords[0]) if len(coords) >= 2 else None
        lat = float(coords[1]) if len(coords) >= 2 else None
        place = str(props.get("place") or "")
        cname, iso3 = _resolve_country(place, "", lat, lng)
        ev_ms = props.get("time")
        ev_date = datetime.fromtimestamp(ev_ms / 1000, tz=UTC).date().isoformat() if ev_ms else ts.date().isoformat()
        rows.append(
            {
                "event_key": f"usgs:{fid}",
                "source": "usgs",
                "_event_ts": (ev_ms / 1000) if ev_ms else None,
                "source_tier": "tier_3_telemetry",
                "hazard_type": "earthquake",
                "severity": sev,
                "country_iso3": iso3,
                "country_name": cname,
                "lat": lat,
                "lng": lng,
                "title": str(props.get("title") or f"M{mag:.1f} earthquake — {place}")[:240],
                "url": str(props.get("url") or ""),
                "event_date": ev_date,
                "expires_at": expires,
                "fetched_at": fetched_at,
            }
        )
    return rows


def _quake_severity(mag: float) -> str:
    return "Red" if mag >= 6.5 else ("Orange" if mag >= 5.5 else "Green")


def emsc_min_magnitude() -> float:
    try:
        return float(os.getenv("EMSC_MIN_MAGNITUDE", "4.5"))
    except ValueError:
        return 4.5


def fetch_emsc_earthquakes(
    days: int = 7, min_magnitude: float | None = None, limit: int = 300, now: datetime | None = None
) -> list[dict[str, Any]]:
    """Fetch recent earthquakes from the EMSC FDSN event service (keyless).

    EMSC (European-Mediterranean Seismological Centre) usually publishes
    Euro-Mediterranean events, including Türkiye, faster and at lower
    magnitudes than USGS. Default threshold: M4.5 (``EMSC_MIN_MAGNITUDE``).
    """
    ts = now or datetime.now(UTC)
    fetched_at = ts.isoformat()
    start = (ts - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S")
    expires = (ts + timedelta(days=7)).isoformat()
    minmag = emsc_min_magnitude() if min_magnitude is None else min_magnitude

    try:
        resp = httpx.get(
            _EMSC_URL,
            params={"format": "json", "starttime": start, "minmag": minmag, "limit": limit, "orderby": "time"},
            timeout=15.0,
        )
        resp.raise_for_status()
        payload = resp.json() if resp.content else {"features": []}
    except Exception as exc:  # noqa: BLE001
        raise HazardFetchError(f"EMSC earthquake fetch failed: {type(exc).__name__}: {exc}") from exc

    rows: list[dict[str, Any]] = []
    for feat in payload.get("features", []) or []:
        props = feat.get("properties") or {}
        uid = str(props.get("unid") or feat.get("id") or "").strip()
        if not uid:
            continue
        try:
            mag = float(props.get("mag") or 0.0)
            lat = float(props["lat"]) if props.get("lat") is not None else None
            lng = float(props["lon"]) if props.get("lon") is not None else None
        except (TypeError, ValueError):
            continue
        region = str(props.get("flynn_region") or "").strip()
        cname, iso3 = _resolve_country(region.title(), "", lat, lng)
        raw_time = str(props.get("time") or "")
        try:
            ev_dt = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
        except ValueError:
            ev_dt = None
        rows.append(
            {
                "event_key": f"emsc:{uid}",
                "source": "emsc",
                "source_tier": "tier_3_telemetry",
                "hazard_type": "earthquake",
                "severity": _quake_severity(mag),
                "country_iso3": iso3,
                "country_name": cname,
                "lat": lat,
                "lng": lng,
                "title": f"M{mag:.1f} earthquake — {region.title() or 'unknown region'}"[:240],
                "url": f"https://www.seismicportal.eu/eventdetails.html?unid={uid}",
                "event_date": ev_dt.date().isoformat() if ev_dt else ts.date().isoformat(),
                "expires_at": expires,
                "fetched_at": fetched_at,
                "_event_ts": ev_dt.timestamp() if ev_dt else None,
            }
        )
    return rows


_CEMS_CATEGORY_MAP = {
    "flood": "flood",
    "storm": "severe_storm",
    "wildfire": "wildfire",
    "fire": "wildfire",
    "earthquake": "earthquake",
    "volcano": "volcano",
    "mass movement": "landslide",
    "landslide": "landslide",
    "drought": "drought",
    "industrial accident": "industrial_accident",
    "humanitarian": "humanitarian",
}
_WKT_POINT = re.compile(r"POINT\s*\(\s*(-?[0-9.]+)\s+(-?[0-9.]+)\s*\)", re.IGNORECASE)


def fetch_cems_activations(days: int = 30, limit: int = 100, now: datetime | None = None) -> list[dict[str, Any]]:
    """Copernicus EMS Rapid Mapping activations (keyless public API).

    An activation means the EU's emergency satellite-mapping service was
    triggered for a disaster; it carries damage-assessment maps. Kept: open
    activations, and closed ones whose event happened within ``days``.
    """
    ts = now or datetime.now(UTC)
    fetched_at = ts.isoformat()
    cutoff = ts - timedelta(days=days)
    try:
        resp = httpx.get(_CEMS_URL, params={"limit": limit, "offset": 0}, timeout=20.0)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:  # noqa: BLE001
        raise HazardFetchError(f"Copernicus EMS fetch failed: {type(exc).__name__}: {exc}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise HazardFetchError("Copernicus EMS fetch failed: unexpected response shape")

    rows: list[dict[str, Any]] = []
    for act in payload["results"]:
        code = str(act.get("code") or "").strip()
        if not code:
            continue
        try:
            event_dt = datetime.fromisoformat(str(act.get("eventTime") or act.get("activationTime") or ""))
        except ValueError:
            event_dt = None
        if event_dt is not None and event_dt.tzinfo is None:
            event_dt = event_dt.replace(tzinfo=UTC)
        closed = bool(act.get("closed"))
        if closed and (event_dt is None or event_dt < cutoff):
            continue
        lat = lng = None
        match = _WKT_POINT.search(str(act.get("centroid") or ""))
        if match:
            lng, lat = float(match.group(1)), float(match.group(2))
        countries = act.get("countries") or []
        names = [c.get("name") if isinstance(c, dict) else c for c in countries]
        names = [str(n).strip() for n in names if n]
        cname, iso3 = _resolve_country(names[0] if names else "", "", lat, lng)
        category = str(act.get("category") or "").strip()
        name = str(act.get("name") or category or code)
        rows.append(
            {
                "event_key": f"cems:{code}",
                "source": "copernicus_ems",
                "source_tier": "tier_2_context",
                "hazard_type": _CEMS_CATEGORY_MAP.get(category.lower(), "other"),
                # An activation is requested only for a significant disaster.
                "severity": "Orange",
                "country_iso3": iso3,
                "country_name": ", ".join(names)[:120] if len(names) > 1 else cname,
                "lat": lat,
                "lng": lng,
                "title": f"Copernicus EMS {code}: {name}"[:240],
                "url": f"https://rapidmapping.emergency.copernicus.eu/{code}/",
                "event_date": (event_dt or ts).date().isoformat(),
                "expires_at": (ts + timedelta(days=3 if closed else 14)).isoformat(),
                "fetched_at": fetched_at,
            }
        )
    return rows


def _distance_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    dlat, dlng = math.radians(lat2 - lat1), math.radians(lng2 - lng1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlng / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def duplicate_quake_keys(rows: list[dict[str, Any]], max_seconds: float = 90.0, max_km: float = 150.0) -> set[str]:
    """EMSC event keys that report the same earthquake as a USGS row in ``rows``.

    Both agencies publish most M5+ events; USGS is kept as the canonical
    record and the EMSC copy is dropped, so maps and briefs do not show one
    quake twice. EMSC-only events (smaller or not yet in USGS) are kept.
    """
    usgs = [r for r in rows if r.get("source") == "usgs" and r.get("_event_ts") and r.get("lat") is not None]
    dupes: set[str] = set()
    for r in rows:
        if r.get("source") != "emsc" or not r.get("_event_ts") or r.get("lat") is None:
            continue
        for u in usgs:
            if abs(u["_event_ts"] - r["_event_ts"]) <= max_seconds and (
                _distance_km(r["lat"], r["lng"], u["lat"], u["lng"]) <= max_km
            ):
                dupes.add(r["event_key"])
                break
    return dupes


def store_hazards(
    rows: list[dict[str, Any]], purge_expired: bool = True, delete_keys: set[str] | None = None
) -> dict[str, int]:
    """Upsert normalized hazard rows into `indicators.db::live_hazards`.

    ``delete_keys`` removes previously stored events (e.g. an EMSC copy of a
    quake that USGS now reports).
    """
    conn = _ind.connect()
    try:
        _ensure_hazards_schema(conn)
        written = 0
        for r in rows:
            conn.execute(
                """
                INSERT OR REPLACE INTO live_hazards (
                    event_key, source, source_tier, hazard_type, severity,
                    country_iso3, country_name, lat, lng, title, url,
                    event_date, expires_at, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    r["event_key"],
                    r["source"],
                    r.get("source_tier", "tier_3_telemetry"),
                    r["hazard_type"],
                    r["severity"],
                    r.get("country_iso3", ""),
                    r.get("country_name", ""),
                    r.get("lat"),
                    r.get("lng"),
                    r["title"],
                    r.get("url", ""),
                    r.get("event_date", ""),
                    r.get("expires_at", ""),
                    r["fetched_at"],
                ),
            )
            written += 1
        for key in sorted(delete_keys or ()):
            conn.execute("DELETE FROM live_hazards WHERE event_key = ?", (key,))
        purged = 0
        if purge_expired:
            now_iso = datetime.now(UTC).isoformat()
            cur = conn.execute("DELETE FROM live_hazards WHERE expires_at != '' AND expires_at < ?", (now_iso,))
            purged = cur.rowcount or 0
        conn.commit()
        return {"written": written, "purged": purged}
    finally:
        conn.close()


def fetch_firms_hazards(
    countries: tuple[str, ...] = ("SDN", "SSD", "COD", "ETH", "SOM", "UKR", "SYR", "YEM", "MMR", "AFG"),
    days: int = 2,
    radius_km: int = 200,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Fetch active thermal anomalies from NASA FIRMS (optional; requires FIRMS_MAP_KEY)."""
    import config
    from reliefweb_api.firms_client import FIRMSClient

    map_key = getattr(config, "FIRMS_MAP_KEY", "") or ""
    if not map_key:
        return []

    try:
        from sitrep.countries import _COUNTRY_TO_ISO3, COUNTRY_COORDS
    except Exception:  # noqa: BLE001
        return []

    iso_to_name = {code: name for name, code in _COUNTRY_TO_ISO3.items()}
    ts = now or datetime.now(UTC)
    fetched_at = ts.isoformat()
    expires = (ts + timedelta(days=3)).isoformat()
    ev_date = ts.date().isoformat()

    client = FIRMSClient(map_key=map_key)
    rows: list[dict[str, Any]] = []
    for iso in countries:
        iso_u = iso.strip().upper()
        cname = iso_to_name.get(iso_u, "")
        coords = COUNTRY_COORDS.get(cname, {})
        lat, lng = coords.get("lat"), coords.get("lng")
        if lat is None or lng is None:
            continue
        try:
            res = client.get_fires(float(lat), float(lng), radius_km=radius_km, days=days)
        except Exception as exc:  # noqa: BLE001
            logger.warning("NASA FIRMS fetch failed for %s: %s", iso_u, exc)
            continue
        if not res.get("ok"):
            continue
        cnt = int(res.get("count") or 0)
        if cnt <= 0:
            continue
        sev = "Orange" if cnt >= 25 else "Green"
        sensor = str(res.get("source") or "VIIRS")
        rows.append(
            {
                "event_key": f"nasa_firms:{iso_u}:{ev_date}",
                "source": "nasa_firms",
                "source_tier": "tier_3_telemetry",
                "hazard_type": "wildfire",
                "severity": sev,
                "country_iso3": iso_u,
                "country_name": cname,
                "lat": float(lat),
                "lng": float(lng),
                "title": f"{cnt} active thermal anomalies in {cname} ({sensor}, {days}d)",
                "url": "https://firms.modaps.eosdis.nasa.gov/map/",
                "event_date": ev_date,
                "expires_at": expires,
                "fetched_at": fetched_at,
            }
        )
    return rows


# live_hazards.source -> run-ledger / registry key. Feeds without a registry
# freshness entry are still recorded so the admin view shows their outcome.
LEDGER_KEYS = {
    "gdacs": "gdacs",
    "nasa_eonet": "eonet",
    "usgs": "usgs",
    "emsc": "emsc",
    "copernicus_ems": "copernicus_ems",
    "nasa_firms": "nasa_firms",
}
LEDGER_SCOPE = "global"


def _ledger_begin(src: str, now: datetime) -> dict[str, Any] | None:
    """Open a run-ledger attempt for one feed; None when the ledger is unavailable or blocked."""
    try:
        from datasources import source_runs

        begin = source_runs.begin_run(LEDGER_KEYS.get(src, src), LEDGER_SCOPE, now.strftime("%Y-%m-%dT%H"))
    except Exception as exc:  # noqa: BLE001 — the ledger must never stop a refresh
        logger.warning("hazards ledger begin failed for %s: %s", src, exc)
        return None
    if begin.get("status") != "running":
        return None
    return begin


def _ledger_finish(begin: dict[str, Any] | None, status: str, *, accepted: int = 0, error: str = "") -> None:
    if not begin:
        return
    try:
        from datasources import source_runs

        source_runs.finish_run(
            begin["run_key"],
            begin["attempt"],
            status,
            error_class="upstream" if error else "",
            error_detail=error[:500],
            pages=1,
            accepted=accepted,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("hazards ledger finish failed: %s", exc)


def refresh_all_hazards(
    sources: tuple[str, ...] = ("gdacs", "nasa_eonet", "usgs", "emsc", "copernicus_ems", "nasa_firms"),
) -> dict[str, Any]:
    """Fetch all enabled hazard feeds, upsert them into SQLite and record each feed in the run ledger.

    A feed that fails is recorded as ``failed`` (its stored events stay in
    place until they expire); a feed that answers with zero events is recorded
    as ``empty``, which still counts as a successful check.
    """
    import config

    now = datetime.now(UTC)
    all_rows: list[dict[str, Any]] = []
    by_source: dict[str, int] = {}
    failed: dict[str, str] = {}

    fetchers = {
        "gdacs": fetch_gdacs_hazards,
        "nasa_eonet": fetch_eonet_hazards,
        "usgs": fetch_usgs_earthquakes,
        "emsc": fetch_emsc_earthquakes,
        "copernicus_ems": fetch_cems_activations,
        "nasa_firms": fetch_firms_hazards,
    }
    for src in sources:
        fn = fetchers.get(src)
        if not fn:
            continue
        if src == "nasa_firms" and not (getattr(config, "FIRMS_MAP_KEY", "") or ""):
            continue  # optional feed, not configured: nothing to fetch or record
        begin = _ledger_begin(src, now)
        try:
            fetched = fn(now=now)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Hazard source %s failed: %s", src, exc)
            failed[src] = str(exc)
            by_source[src] = 0
            _ledger_finish(begin, "failed", error=str(exc))
            continue
        by_source[src] = len(fetched)
        all_rows.extend(fetched)
        _ledger_finish(begin, "ok" if fetched else "empty", accepted=len(fetched))

    dupes = duplicate_quake_keys(all_rows)
    all_rows = [r for r in all_rows if r["event_key"] not in dupes]
    stats = store_hazards(all_rows, purge_expired=True, delete_keys=dupes)
    return {
        "ok": not failed,
        "duplicates_dropped": len(dupes),
        "refreshed_at": now.isoformat(),
        "by_source": by_source,
        "failed": failed,
        **stats,
    }


def get_active_hazards(
    *,
    country_iso3: str | None = None,
    country_name: str | None = None,
    source: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """Read active (non-expired) hazards from SQLite, sorted Red -> Orange -> Green."""
    conn = _ind.connect()
    try:
        _ensure_hazards_schema(conn)
        now_iso = datetime.now(UTC).isoformat()
        clauses = ["(expires_at = '' OR expires_at >= ?)"]
        params: list[Any] = [now_iso]
        if country_iso3:
            clauses.append("country_iso3 = ?")
            params.append(country_iso3.strip().upper())
        if country_name:
            clauses.append("LOWER(country_name) = ?")
            params.append(country_name.strip().lower())
        if source:
            clauses.append("source = ?")
            params.append(source.strip().lower())
        params.append(max(1, min(int(limit or 200), 500)))
        sql = f"SELECT * FROM live_hazards WHERE {' AND '.join(clauses)} ORDER BY event_date DESC LIMIT ?"
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        rows.sort(
            key=lambda r: (
                _SEVERITY_RANK.get(r.get("severity", "Green"), 3),
                -(len(r.get("event_date") or "")),
                r.get("event_date") or "",
            ),
            reverse=False,
        )
        # Sort by severity asc, then event_date desc cleanly
        rows.sort(key=lambda r: (_SEVERITY_RANK.get(r.get("severity", "Green"), 3), ""))
        return rows
    finally:
        conn.close()


def hazards_by_country() -> dict[str, list[dict[str, Any]]]:
    """Return active hazards keyed by both ISO3 (upper) and country name (lower)."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in get_active_hazards(limit=500):
        iso = (row.get("country_iso3") or "").strip().upper()
        cname = (row.get("country_name") or "").strip().lower()
        if iso:
            grouped.setdefault(iso, []).append(row)
        if cname:
            grouped.setdefault(cname, []).append(row)
    return grouped


def hazards_meta() -> dict[str, Any]:
    """Summary metadata for Map / Chat / MCP freshness checks."""
    conn = _ind.connect()
    try:
        _ensure_hazards_schema(conn)
        now_iso = datetime.now(UTC).isoformat()
        rows = conn.execute(
            "SELECT source, severity, COUNT(*) AS cnt, MAX(fetched_at) AS last_fetch "
            "FROM live_hazards WHERE (expires_at = '' OR expires_at >= ?) GROUP BY source, severity",
            (now_iso,),
        ).fetchall()
        by_source: dict[str, int] = {}
        by_severity: dict[str, int] = {}
        last_fetch = ""
        total = 0
        for r in rows:
            cnt = int(r["cnt"])
            total += cnt
            by_source[r["source"]] = by_source.get(r["source"], 0) + cnt
            by_severity[r["severity"]] = by_severity.get(r["severity"], 0) + cnt
            if (r["last_fetch"] or "") > last_fetch:
                last_fetch = r["last_fetch"] or ""
        return {
            "active_total": total,
            "by_source": by_source,
            "by_severity": by_severity,
            "last_fetched_at": last_fetch or None,
            "source_tier": "tier_3_telemetry",
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh keyless live hazards (GDACS + NASA EONET + USGS + EMSC)")
    parser.add_argument("--refresh", action="store_true", help="Fetch all keyless feeds and store in SQLite")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    if args.refresh:
        result = refresh_all_hazards()
        logger.info("Live hazards refreshed: %s", result)
        # Non-zero only when every attempted feed failed; one failing feed is
        # visible in the run ledger and must not mark the whole refresh as down.
        attempted = result.get("by_source") or {}
        return 1 if attempted and len(result.get("failed") or {}) == len(attempted) else 0
    print(hazards_meta())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
