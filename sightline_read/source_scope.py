"""
sightline_read.source_scope — which URLs are Sightline's own sources.

`outside_checker()` is the is_outside callable that the SITREP gate, the figure
check and verify_claims share: True for a web source Sightline does not hold,
False for a report in the corpus or a stored indicator source (or a registry
page), None when that cannot be told. Read-only; no network call.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from pathlib import Path

from sightline_read import verify
from sightline_read.indicator_match import _same_source, _url_key


def _indicator_source_urls() -> list[str] | None:
    """Distinct source_url values of the indicator store, read-only.

    A missing store holds no rows, so it yields none. The store is not created here.
    None when the store cannot be read (unreadable file, or an old store without the
    table): the caller then cannot tell indicator sources apart from other URLs.
    """
    from datasources import indicators as indicator_store

    path = Path(indicator_store.db_path())
    if not path.exists():
        return []
    conn = None
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
        rows = conn.execute("SELECT DISTINCT source_url FROM indicator_points WHERE source_url != ''").fetchall()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
    return [str(row[0]) for row in rows]


def _registry_urls() -> list[str]:
    from datasources import registry

    return [url for spec in registry.all_sources() for url in (spec.citation_url, spec.docs_url) if url]


def make_outside_checker(known_urls: list[str], *, complete: bool = True) -> Callable[[str], bool | None]:
    """is_outside for check_draft: True for a source outside Sightline, False inside, None when unknown.

    Inside means a report in the corpus has the URL, or the URL equals one of
    `known_urls` (indicator source_url, registry citation_url or docs_url). When
    `complete` is False, `known_urls` may be missing some indicator sources, so a URL
    that is in neither place is unknown rather than outside.
    """
    known = [key for key in map(_url_key, known_urls) if key is not None]

    def is_outside(url: str) -> bool | None:
        in_corpus = verify.url_in_corpus(url)
        if in_corpus is True:
            return False
        key = _url_key(url)
        if key is not None and any(_same_source(key, stored) for stored in known):
            return False
        return None if in_corpus is None or not complete else True

    return is_outside


def outside_checker() -> Callable[[str], bool | None]:
    """make_outside_checker over the indicator store and the source registry.

    The known URLs are read on the first call, not when the checker is built.
    """
    loaded: dict[str, Callable[[str], bool | None]] = {}

    def is_outside(url: str) -> bool | None:
        if "check" not in loaded:
            indicator_urls = _indicator_source_urls()
            loaded["check"] = make_outside_checker(
                (indicator_urls or []) + _registry_urls(), complete=indicator_urls is not None
            )
        return loaded["check"](url)

    return is_outside
