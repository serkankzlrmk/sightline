"""Frankfurter FX tools — keyless exchange rates for MPCA / procurement analysis."""

from __future__ import annotations

import json
import logging

from langchain_core.tools import tool

from reliefweb_api.frankfurter_client import get_frankfurter_client, init_frankfurter_client

logger = logging.getLogger(__name__)


@tool
def fx_rate(base: str, quote: str) -> str:
    """Get the current exchange rate between two currencies (ECB reference data).

    Use for cash-transfer/MPCA purchasing-power and local procurement analysis where a
    figure quoted in one currency must be expressed in another. This is tier_1_core
    reference data; always state the rate date and the source (ECB via Frankfurter).

    Args:
        base: source currency, ISO-4217 code, e.g. "USD".
        quote: target currency, ISO-4217 code, e.g. "SDG".
    """
    client = get_frankfurter_client()
    if client is None:
        return json.dumps({"ok": False, "error": "FX client not initialised"})
    result = client.rate(base, quote)
    return json.dumps(result, ensure_ascii=False)


@tool
def fx_convert(amount: float, base: str, quote: str) -> str:
    """Convert an amount between currencies using the current ECB reference rate.

    Use when a budget, cost or cash-transfer value is quoted in one currency and the
    analysis needs another. Report the converted value together with the rate date and
    flag it as an estimate that treasury rates may differ from.

    Args:
        amount: numeric amount in the base currency.
        base: source currency ISO-4217 code.
        quote: target currency ISO-4217 code.
    """
    client = get_frankfurter_client()
    if client is None:
        return json.dumps({"ok": False, "error": "FX client not initialised"})
    rate = client.rate(base, quote)
    if not rate.get("ok"):
        return json.dumps(rate, ensure_ascii=False)
    try:
        value = float(amount) * float(rate["rate"])
    except (TypeError, ValueError):
        return json.dumps({"ok": False, "error": "amount must be numeric"})
    return json.dumps(
        {
            "ok": True,
            "amount": float(amount),
            "base": rate["base"],
            "quote": rate["quote"],
            "rate": rate["rate"],
            "converted": round(value, 2),
            "date": rate["date"],
            "source": rate["source"],
            "note": "ECB reference rate; treasury settlement rates may differ.",
        },
        ensure_ascii=False,
    )


FRANKFURTER_TOOLS = [fx_rate, fx_convert]


def init_frankfurter_tools(**kwargs) -> bool:
    return init_frankfurter_client(**kwargs)
