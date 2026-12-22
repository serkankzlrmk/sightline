"""HDX HAPI offset pagination shared by the WFP chat and ingest readers.

WFP VAM publishes monthly market prices going back to the 1990s for some
countries (Syria alone has hundreds of thousands of rows). Reading a whole
country history to find its newest month took minutes, so every read here is
bounded: a ``start_date`` window on the HAPI query and a page cap.
"""

import re
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

PAGE_SIZE = 10_000
# Ingest keeps 12 months locally; the live chat fallback only needs recent months.
INGEST_WINDOW_DAYS = 365
LIVE_WINDOW_DAYS = 180
MAX_PAGES = 20
LIVE_MAX_PAGES = 3
# Commodities are published with different delays (in Syria, food prices have trailed
# fuel by two months), so each series keeps its own newest period. A series whose
# newest period is this far behind the country's newest is treated as discontinued.
SERIES_MAX_LAG_DAYS = 92

# Order in which WFP commodity categories fill a country's limited number of indicator
# series, so the selection resembles a food basket plus fuel instead of whatever sorts
# first alphabetically. Repeated entries give a category more places per round.
_BASKET_ORDER = (
    "cereals and tubers",
    "oil and fats",
    "pulses and nuts",
    "non-food",
    "cereals and tubers",
    "miscellaneous food",
    "cereals and tubers",
    "meat, fish and eggs",
    "milk and dairy",
    "vegetables and fruits",
)
_STAPLE = re.compile(
    r"^(?!milling cost).*\b(rice|flour|bread|wheat|sorghum|maize|millet|cassava|teff|oil|lentils|beans|sugar"
    r"|eggs|milk|tomatoes|onions|potatoes|diesel|petrol|gasoline)\b",
    re.IGNORECASE,
)

_HTTP_STATUS = re.compile(r"\bHTTP (\d{3})\b")


def _status_from_error(error: str) -> str:
    """HDXResult carries no status code; its error text starts with "HTTP <code>:"."""
    match = _HTTP_STATUS.search(error)
    return match.group(1) if match else ""


def window_start(days: int, today: date | None = None) -> str:
    """ISO date ``days`` before today (UTC): the HAPI ``start_date`` filter."""
    today = today or datetime.now(UTC).date()
    return (today - timedelta(days=max(1, int(days)))).isoformat()


def fetch_page(client, country: str, offset: int, start_date: str = "") -> dict:
    params = {"location_code": country, "limit": PAGE_SIZE}
    if start_date:
        params["start_date"] = start_date
    if offset:
        params["offset"] = offset
    result = client.get_food_prices_sync(**params)
    if not result.success:
        error = str(result.error or "")
        failure = {"ok": False, "error": f"{country} at offset {offset}: {error}"}
        status = getattr(result, "status_code", None) or _status_from_error(error)
        if status:
            failure["status_code"] = status
        elif "rate limit" in error.lower():
            # The client's own limiter failed fast; this is not an upstream 5xx.
            failure["error_class"] = "rate_limit"
        else:
            failure["error_class"] = "network"
        return failure
    rows = result.data.get("data") if isinstance(result.data, dict) else result.data
    if not isinstance(rows, list):
        return {"ok": False, "error_class": "parse", "error": f"Invalid WFP page at offset {offset}"}
    return {"ok": True, "data": rows, "status_code": "200"}


def _matches(row: dict, needle: str) -> bool:
    return not needle or any(needle in str(row.get(k) or "").lower() for k in ("commodity_name", "commodity_category"))


def series_key(row: dict) -> tuple[str, str, str]:
    """(commodity, currency, unit): prices are never compared across currencies or units."""
    return (
        str(row.get("commodity_name") or "").strip(),
        str(row.get("currency_code") or "LOCAL").strip().upper(),
        str(row.get("unit") or "unit").strip(),
    )


def _end(row: dict) -> str:
    return str(row.get("reference_period_end") or "")[:10]


def latest_rows(rows: list, commodity: str = "", max_lag_days: int = SERIES_MAX_LAG_DAYS) -> list[dict]:
    """The rows of each series' newest reference period (ties kept), optionally filtered by commodity.

    A series is one (commodity, currency, unit). Series whose newest period ends more
    than ``max_lag_days`` before the newest period of any series are left out.
    """
    needle = commodity.strip().lower()
    matching = [r for r in rows if isinstance(r, dict) and _end(r) and _matches(r, needle)]
    newest: dict[tuple[str, str, str], str] = {}
    for row in matching:
        key = series_key(row)
        if _end(row) > newest.get(key, ""):
            newest[key] = _end(row)
    if not newest:
        return []
    overall = max(newest.values())
    try:
        cutoff = (date.fromisoformat(overall) - timedelta(days=max_lag_days)).isoformat()
    except ValueError:
        cutoff = ""
    return [r for r in matching if _end(r) == newest[series_key(r)] and newest[series_key(r)] >= cutoff]


def select_series(rows: list[dict], limit: int) -> list[tuple[str, str, str]]:
    """At most ``limit`` series keys that together cover a basic basket, in a fixed order.

    Categories take turns in ``_BASKET_ORDER``; unknown categories come last. Within a
    category, commodities not yet represented come first ("Bread (shop)" and
    "Bread (bakery)" are one commodity), then staples, then the most observed series.
    """
    counts: dict[tuple[str, str, str], int] = {}
    categories: dict[tuple[str, str, str], str] = {}
    for row in rows:
        key = series_key(row)
        counts[key] = counts.get(key, 0) + 1
        category = str(row.get("commodity_category") or "").strip().lower()
        if category in _BASKET_ORDER:
            categories.setdefault(key, category)

    ranked = sorted(counts, key=lambda k: (not _STAPLE.search(k[0]), -counts[k], k))
    queues: dict[str, list[tuple[str, str, str]]] = {}
    repeats: dict[str, list[tuple[str, str, str]]] = {}
    seen: set[str] = set()
    for key in ranked:
        name = key[0].split("(")[0].strip().lower()
        # Fuels share a name ("Fuel (diesel)", "Fuel (gas)") but are different goods.
        base = key[0].lower() if name == "fuel" else name
        target = repeats if base in seen else queues
        seen.add(base)
        target.setdefault(categories.get(key, ""), []).append(key)
    for category, keys in repeats.items():
        queues.setdefault(category, []).extend(keys)

    chosen: list[tuple[str, str, str]] = []
    while len(chosen) < limit and any(queues.get(c) for c in _BASKET_ORDER):
        for category in _BASKET_ORDER:
            if queues.get(category):
                chosen.append(queues[category].pop(0))
    chosen.extend(queues.get("", []))
    return chosen[: max(0, limit)]


def all_rows(read_page: Callable[[int], dict], max_pages: int = MAX_PAGES) -> dict:
    """Every row the (date-windowed) query returns, at most ``max_pages`` pages."""
    rows: list[dict] = []
    offset = 0
    for _ in range(max(1, int(max_pages))):
        page = read_page(offset)
        if not page["ok"]:
            return {**page, "rows_seen": offset}
        batch = page["data"]
        rows.extend(r for r in batch if isinstance(r, dict))
        offset += len(batch)
        if len(batch) < PAGE_SIZE:
            return {"ok": True, "data": rows, "rows_seen": offset, "status_code": page["status_code"]}
    return {
        "ok": False,
        "error_class": "too_large",
        "error": f"more than {max_pages * PAGE_SIZE} rows in the window; narrow the query",
        "rows_seen": offset,
    }


def latest_period(read_page: Callable[[int], dict], commodity: str = "", max_pages: int = MAX_PAGES) -> dict:
    """The newest matching period across all pages of the (date-windowed) query."""
    result = all_rows(read_page, max_pages=max_pages)
    if not result["ok"]:
        return result
    return {**result, "data": latest_rows(result["data"], commodity)}
