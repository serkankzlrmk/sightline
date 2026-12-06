"""HDX HAPI offset pagination shared by the WFP chat and ingest readers."""

from collections.abc import Callable

PAGE_SIZE = 10_000


def fetch_page(client, country: str, offset: int) -> dict:
    params = {"location_code": country, "limit": PAGE_SIZE}
    if offset:
        params["offset"] = offset
    result = client.get_food_prices_sync(**params)
    if not result.success:
        return {
            "ok": False,
            "status_code": getattr(result, "status_code", None) or 503,
            "error": f"{country} at offset {offset}: {result.error}",
        }
    rows = result.data.get("data") if isinstance(result.data, dict) else result.data
    if not isinstance(rows, list):
        return {"ok": False, "error_class": "parse", "error": f"Invalid WFP page at offset {offset}"}
    return {"ok": True, "data": rows, "status_code": "200"}


def latest_period(read_page: Callable[[int], dict], commodity: str = "") -> dict:
    """Keep only the newest matching period in memory, including ties across pages."""
    needle = commodity.strip().lower()
    latest = ""
    matching = []
    offset = 0
    while True:
        page = read_page(offset)
        if not page["ok"]:
            return {**page, "rows_seen": offset}
        rows = page["data"]
        for row in rows:
            if not isinstance(row, dict):
                continue
            if needle and not any(
                needle in str(row.get(k) or "").lower() for k in ("commodity_name", "commodity_category")
            ):
                continue
            end = str(row.get("reference_period_end") or "")[:10]
            if not end or end < latest:
                continue
            if end > latest:
                matching = []
                latest = end
            matching.append(row)
        offset += len(rows)
        if len(rows) < PAGE_SIZE:
            return {"ok": True, "data": matching, "rows_seen": offset, "status_code": page["status_code"]}
