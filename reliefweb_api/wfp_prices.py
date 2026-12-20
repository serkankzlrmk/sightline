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


def latest_rows(rows: list, commodity: str = "") -> list[dict]:
    """The rows of the newest reference period (ties kept), optionally filtered by commodity."""
    needle = commodity.strip().lower()
    latest = ""
    matching: list[dict] = []
    for row in rows:
        if not isinstance(row, dict) or not _matches(row, needle):
            continue
        end = str(row.get("reference_period_end") or "")[:10]
        if not end or end < latest:
            continue
        if end > latest:
            matching = []
            latest = end
        matching.append(row)
    return matching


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
