"""
datasources/provenance.py — the provenance contract every stored number carries.

Four fields are mandatory on every indicator point (docs/LOCAL_FIRST_ROADMAP_TR.md
§2.3, docs/DATA_INTEGRATION_PLAN.md §2):

    source            registry key of the upstream (fts, hdx, ...)
    source_url        https citation URL, record- or dataset-level; never carries
                      credentials (HDX app identifier, ReliefWeb appname, tokens)
    reference_period  start/end dates the observation is valid for
    fetched_at        when the upstream last confirmed the value (UTC)

Two clocks are kept apart on purpose: `fetched_at` drives sync and freshness
TTLs, the reference period / as-of date drives the "this data is old" warning
shown to users.

Write-side resolvers raise ValueError (the indicator store re-raises them as
IndicatorValidationError so the point is rejected, never coerced). The
read-side `provenance_block` never raises: it fills rows whose provenance
columns are empty (written after migration v2 by an older image) from the
registry citation URL, the as-of date and `ingested_at`, and flags them
`provenance_complete=False`. Rows that existed before v2 were backfilled by the
migration and read as complete, with a dataset-level citation where no record
URL was known.

This module must not import `datasources.indicators` (that module imports us).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from datasources.registry import get_source

CREDENTIAL_QUERY_KEYS: frozenset[str] = frozenset(
    {
        "app_identifier",
        "appname",
        "api_key",
        "apikey",
        "key",
        "token",
        "access_token",
        "password",
        "secret",
        "client_secret",
        "x_api_key",
        "x_amz_signature",
        "x_amz_credential",
        "sig",
        "signature",
    }
)
MAX_URL_LENGTH = 2048
MAX_CLOCK_SKEW = timedelta(seconds=300)


def validate_source_url(url: str) -> str:
    """Return the stripped URL or raise ValueError if it is not a safe https citation."""
    value = (url or "").strip()
    if not value:
        raise ValueError("source_url is empty")
    if len(value) > MAX_URL_LENGTH:
        raise ValueError(f"source_url longer than {MAX_URL_LENGTH} characters")
    parts = urlsplit(value)
    if parts.scheme.lower() != "https":
        raise ValueError("source_url must be https")
    if not parts.netloc:
        raise ValueError("source_url has no host")
    if parts.username or parts.password:
        raise ValueError("source_url carries credentials in its user-info part")
    # Keys are compared case-insensitively with "-" folded to "_" (api-key == api_key);
    # the fragment is checked too because some services sign URLs there.
    for component in (parts.query, parts.fragment):
        for key, _ in parse_qsl(component, keep_blank_values=True):
            if key.strip().lower().replace("-", "_") in CREDENTIAL_QUERY_KEYS:
                raise ValueError(f"source_url contains a credential parameter: {key}")
    return value


def _citation_url(source: str) -> str:
    spec = get_source(source)
    return spec.citation_url if spec else ""


def resolve_source_url(source: str, url: str) -> str:
    """Point URL when given, else the registry citation URL; validated either way."""
    candidate = (url or "").strip() or _citation_url(source)
    if not candidate:
        raise ValueError(f"no source_url and no registry citation_url for source {source}")
    return validate_source_url(candidate)


def _iso_date(value: str, field_name: str) -> str:
    try:
        return date.fromisoformat(str(value).strip()).isoformat()
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be YYYY-MM-DD, got {value!r}") from exc


def resolve_reference_period(as_of_date: str, start: str, end: str) -> tuple[str, str]:
    """(start, end); a missing bound defaults to the as-of date. Future ends are allowed."""
    start_v = _iso_date(start or as_of_date, "reference_period_start")
    end_v = _iso_date(end or as_of_date, "reference_period_end")
    if start_v > end_v:
        raise ValueError("reference_period start after end")
    return start_v, end_v


def _parse_utc(value: str) -> datetime:
    raw = str(value).strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def resolve_fetched_at(fetched_at: str, now: str) -> str:
    """Normalised UTC fetch time; defaults to `now`; rejects values ahead of `now`."""
    reference = _parse_utc(now)
    if not (fetched_at or "").strip():
        return reference.isoformat(timespec="seconds")
    try:
        moment = _parse_utc(fetched_at)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"fetched_at must be ISO 8601, got {fetched_at!r}") from exc
    if moment - reference > MAX_CLOCK_SKEW:
        raise ValueError("fetched_at is in the future")
    return moment.isoformat(timespec="seconds")


def provenance_block(row: Mapping[str, Any]) -> dict:
    """Read-side provenance shape for one stored row (never raises)."""
    source = str(row.get("source") or "")
    stored_url = str(row.get("source_url") or "")
    stored_start = str(row.get("reference_period_start") or "")
    stored_end = str(row.get("reference_period_end") or "")
    stored_fetched = str(row.get("fetched_at") or "")
    as_of = str(row.get("as_of_date") or "")
    return {
        "source": source,
        "source_url": stored_url or _citation_url(source),
        "reference_period": {"start": stored_start or as_of, "end": stored_end or as_of},
        "fetched_at": stored_fetched or str(row.get("ingested_at") or ""),
        "provenance_complete": bool(stored_url and stored_start and stored_end and stored_fetched),
    }
