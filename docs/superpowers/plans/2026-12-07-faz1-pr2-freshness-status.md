# Faz 1 / PR 1.2 — Source Freshness + `/status` Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Every locally stored source gets a freshness verdict (`fresh | aging | stale | failing | never`) from its sync clock, published on a public `GET /api/status/sources`, the `/status` page, MCP `get_index_status`, and an `alert_check.py` rule.

**Architecture:** The registry declares `freshness_ttl_s` / `hard_max_age_s` per source. A new `datasources/freshness.py` probes the three local stores (`indicator_points`, `live_hazards`, corpus `reports`) with one grouped query each, overlays the A04 run ledger's last-attempt failure, and classifies. It never raises: a store it cannot open is listed in `unavailable_stores`. The HTTP surfaces share a 60-second in-process cache.

**Tech Stack:** Python 3.12, SQLite, Flask blueprints, FastMCP, pytest, ruff.

**Spec:** `docs/LOCAL_FIRST_ROADMAP_TR.md` — §2.3 (two clocks), §2.4 (TTL table), §3.3 "Tazelik göstergeleri" and "`/status` entegrasyonu", §5 PR 1.2 row. Builds on PR 1.1 (`indicator_points.fetched_at`).

## Global Constraints

- Status is driven by the **sync clock** only: `fetched_at` (indicators, hazards) and `ingested_at` (corpus). `latest_observation` (as-of / event / report date) is reported alongside and never changes the status (spec §2.3).
- Status values, exactly: `fresh`, `aging`, `stale`, `failing`, `never`. Precedence: `failing` > `never` > `fresh` (`age_s < ttl_s`) > `aging` (`age_s < hard_max_age_s`) > `stale`.
- Public payloads carry no secrets: no URLs, no env-var names, no `error_detail`; the upstream error is reported only as its class (`last_error_class`).
- Nothing on this path raises to a caller: snapshot, endpoint, page, MCP tool and alert rule all degrade.
- Cache: 60 s, in-process; HTTP `Cache-Control: public, max-age=60`.
- No new dependencies. `ruff check . && ruff format --check .` clean (line length 120).
- Test baseline: only the 17 `chromadb`-dependent failures/errors (`tests/test_vector_store.py`, `tests/test_sitrep.py::TestSITREPEndpoints` ×3, `tests/test_sightline_read.py::test_country_brief_redirects_artifact_when_output_is_read_only`) may fail.
- Never `git add` files under `static/` (local LFS phantom diffs). Commit messages end with the session's trailer lines.

**TTL values (registry; seconds).** Spec §2.4 values, except hazards and ReliefWeb (see ruling below):

| Source key | `freshness_ttl_s` | `hard_max_age_s` |
|---|---|---|
| `fts` | 86400 (24 h) | 259200 (72 h) |
| `hdx`, `unhcr_population`, `idmc`, `iom_dtm`, `ipc_hapi` | 604800 (7 d) | 2592000 (30 d) |
| `wfp_vam` | 604800 (7 d) | 1814400 (21 d) |
| `gdacs`, `eonet` | 93600 (26 h) | 259200 (72 h) |
| `reliefweb` | 93600 (26 h) | 259200 (72 h) |

Every other source keeps `0/0` and is not tracked (not stored locally, or not configured by default, e.g. `firms`).

**Planning ruling — hazards/ReliefWeb TTLs:** spec §2.4 gives 1 h (hazards 6 h hard max; ReliefWeb 24 h), but today `scripts/daily_scheduler.sh` refreshes both once a day. With spec values they would read `stale` permanently and the alert would always fire. Faz 1 uses the daily cadence (26 h / 72 h); Faz 2's hourly sync PR tightens them to the spec values. Cost if wrong: hazards look healthier than the 1 h SLA for one phase.

## Review Focus

1. **Corpus DB missing or read-only** (MCP container, fresh deploy): the snapshot still returns every indicator/hazard source, `reliefweb` is `never`, and `"corpus"` is in `unavailable_stores`. `/status` still returns 200. → Task 1 `test_missing_corpus_is_unavailable_not_fatal`.
2. **Odd timestamps:** naive `ingested_at` (`2026-12-06T06:00:00`), `+00:00` hazards timestamps and garbage strings. Naive values count as UTC; garbage counts as no fetch (`never`). Nothing crashes. → Task 1 `test_naive_and_garbage_timestamps`.
3. **Clock skew:** a `fetched_at` a few seconds in the future gives `age_s == 0` and `fresh`, not a negative age. → Task 1 `test_future_fetch_clamps_to_zero`.
4. **Secret leakage on the public endpoint:** each entry carries exactly the documented keys, no URL and no error detail. → Task 2 `test_status_sources_entry_keys_are_whitelisted`.
5. **Ledger failure vs fresh data:** FTS's last ledger attempt `failed` while its data is still within TTL gives `failing` plus `last_error_class`. When the ledger cannot be read, status falls back to age. → Task 1 `test_ledger_failure_overrides_fresh`, `test_ledger_unavailable_falls_back_to_age`.

Out of scope: the spec's "open dead-letter count" per source arrives with the dead-letter table in PR 2.6.

Known limitation (documented, not tested): a hazard feed that legitimately returns zero events writes no rows, so its `fetched_at` stops advancing and it drifts to `aging`. The Faz 2 ledger for hazards fixes this.

---

### Task 1: Registry TTLs + `datasources/freshness.py`

**Files:**
- Modify: `datasources/registry.py` (`SourceSpec`; the 10 specs in the TTL table)
- Create: `datasources/freshness.py`
- Create: `tests/test_freshness.py`
- Modify: `docs/DATA_SOURCES.md` (new "Freshness SLA" section after the integrated-sources table: the TTL table, the five statuses with their precedence, and the hazards/ReliefWeb Faz 1 note)

**Interfaces:**
- Consumes: `datasources.indicators.connect()` (indicator store; `live_hazards` lives in the same DB), `datasources.registry.SOURCES` / `get_source`, `datasources.indicators.TIERS`, `datasources.provenance._parse_utc` (naive → UTC), `datasources.source_runs.source_state(source)`, `STATUS_FAILED` and `STATUS_PARTIAL`.
- Produces:
  - `SourceSpec.freshness_ttl_s: int = 0`, `SourceSpec.hard_max_age_s: int = 0`.
  - `freshness.STATUSES = ("fresh", "aging", "stale", "failing", "never")`
  - `freshness.classify(age_s: int | None, ttl_s: int, hard_max_age_s: int, *, failing: bool = False) -> str`
  - `freshness.source_freshness(*, now: datetime | None = None, corpus_db_path: str | None = None) -> dict` returns `{"generated_at": str, "sources": list[dict], "unavailable_stores": list[str]}`. Each entry has exactly the keys `source, label, tier, status, fetched_at, age_s, ttl_s, hard_max_age_s, latest_observation, records, last_error_class`. Entries are sorted by tier (the `TIERS` order), then by key. `corpus_db_path=None` means `config.DB_PATH`, imported lazily.
  - `freshness.cached_snapshot(*, ttl_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> dict` and `freshness.reset_cache() -> None`.

- [ ] **Step 1: Write the failing tests** in `tests/test_freshness.py`. Fixture `stores(tmp_path)`: `indicators.configure(str(tmp_path / "ind.db"))`, a corpus DB at `tmp_path / "corpus.db"` with `CREATE TABLE reports (id INTEGER PRIMARY KEY, date TEXT, ingested_at TEXT)`, and `freshness.reset_cache()`. Teardown runs `indicators.configure("")` and `reset_cache()`. Write hazards through `datasources.hazards.store_hazards(rows, purge_expired=False)` or by direct INSERT after `_ensure_hazards_schema`, whichever the module allows. Use `NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)`. The fixture yields a `SimpleNamespace(corpus=str(corpus_path))`; helper `_entry(snap, key)` returns the entry whose `source == key` (fails the test if absent).

```python
def test_registry_ttls_match_plan():
    assert (get_source("fts").freshness_ttl_s, get_source("fts").hard_max_age_s) == (86400, 259200)
    assert (get_source("wfp_vam").freshness_ttl_s, get_source("wfp_vam").hard_max_age_s) == (604800, 1814400)
    assert (get_source("reliefweb").freshness_ttl_s, get_source("gdacs").hard_max_age_s) == (93600, 259200)
    assert get_source("worldbank").freshness_ttl_s == 0
    assert all(s.hard_max_age_s >= s.freshness_ttl_s for s in SOURCES.values())

@pytest.mark.parametrize("age,failing,expected", [
    (None, False, "never"), (0, False, "fresh"), (99, False, "fresh"), (100, False, "aging"),
    (299, False, "aging"), (300, False, "stale"), (None, True, "failing"), (5, True, "failing"),
])
def test_classify(age, failing, expected):
    assert freshness.classify(age, 100, 300, failing=failing) == expected

def test_indicator_source_fresh_and_never(stores):
    # store one fts point with fetched_at = NOW - 1h, as_of 2026-11-30
    snap = freshness.source_freshness(now=NOW, corpus_db_path=stores.corpus)
    fts = _entry(snap, "fts")
    assert (fts["status"], fts["age_s"], fts["latest_observation"], fts["records"]) == ("fresh", 3600, "2026-11-30", 1)
    assert _entry(snap, "hdx")["status"] == "never" and _entry(snap, "hdx")["age_s"] is None

def test_status_uses_fetch_clock_not_observation(stores):
    # fts point with as_of_date 2020-01-01 but fetched_at NOW - 1h  -> still "fresh"
    ...
    assert _entry(snap, "fts")["status"] == "fresh"

def test_aging_and_stale(stores):
    # hdx fetched NOW - 8d -> aging; fts fetched NOW - 4d -> stale

def test_hazards_aliases(stores):
    # live_hazards rows with source "gdacs" (NOW-2h) and "nasa_eonet" (NOW-30h)
    assert _entry(snap, "gdacs")["status"] == "fresh"
    assert _entry(snap, "eonet")["status"] == "aging"

def test_corpus_reliefweb(stores):
    # reports row ingested_at NOW - 2h, date 2026-12-06
    rw = _entry(snap, "reliefweb")
    assert (rw["status"], rw["latest_observation"], rw["records"]) == ("fresh", "2026-12-06", 1)

def test_missing_corpus_is_unavailable_not_fatal(stores, tmp_path):
    snap = freshness.source_freshness(now=NOW, corpus_db_path=str(tmp_path / "nope.db"))
    assert "corpus" in snap["unavailable_stores"]
    assert _entry(snap, "reliefweb")["status"] == "never"
    assert _entry(snap, "fts")  # indicator sources still listed

def test_naive_and_garbage_timestamps(stores):
    # reports ingested_at "2026-12-07T10:00:00" (naive) -> age 7200, fresh
    # live_hazards gdacs fetched_at "not-a-date" -> never
    ...

def test_future_fetch_clamps_to_zero(stores):
    # fts fetched_at NOW + 30s (written directly: the write gate allows <=300 s skew)
    assert _entry(snap, "fts")["age_s"] == 0 and _entry(snap, "fts")["status"] == "fresh"

def test_ledger_failure_overrides_fresh(stores, monkeypatch):
    monkeypatch.setattr(source_runs, "source_state",
        lambda s, scope=None: {"last_attempt_status": "failed", "last_error_class": "rate_limit"} if s == "fts" else None)
    fts = _entry(freshness.source_freshness(now=NOW, corpus_db_path=stores.corpus), "fts")
    assert (fts["status"], fts["last_error_class"]) == ("failing", "rate_limit")

def test_ledger_unavailable_falls_back_to_age(stores, monkeypatch):
    def boom(*a, **k): raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(source_runs, "source_state", boom)
    assert _entry(freshness.source_freshness(now=NOW, corpus_db_path=stores.corpus), "fts")["status"] == "fresh"

def test_entries_sorted_by_tier_then_key(stores):
    keys = [(e["tier"], e["source"]) for e in snap["sources"]]
    assert keys == sorted(keys, key=lambda t: (indicators.TIERS.index(t[0]), t[1]))

def test_cached_snapshot_reuses_within_ttl(monkeypatch):
    calls = []
    monkeypatch.setattr(freshness, "source_freshness", lambda **k: calls.append(1) or {"sources": []})
    t = [0.0]
    freshness.reset_cache()
    freshness.cached_snapshot(clock=lambda: t[0]); t[0] = 59.0; freshness.cached_snapshot(clock=lambda: t[0])
    assert len(calls) == 1
    t[0] = 61.0; freshness.cached_snapshot(clock=lambda: t[0])
    assert len(calls) == 2
```

Fill in the `...` fixture writes. Use `indicators.store_points` with an explicit `fetched_at` where the write gate allows it. Use a direct SQL `UPDATE indicator_points SET fetched_at=?` for future or ancient values.

- [ ] **Step 2: Run to verify failure**
Run: `python -m pytest tests/test_freshness.py -q`
Expected: FAIL (`ModuleNotFoundError: datasources.freshness` / `AttributeError: freshness_ttl_s`).

- [ ] **Step 3: Implement.**
  - **Registry:** add the two fields after `citation_url`, with a one-line comment that points at spec §2.4, and set the TTL table values.
  - **Probes**, one grouped query per store:
    - indicators: `SELECT source, MAX(fetched_at), MAX(as_of_date), COUNT(*) FROM indicator_points GROUP BY source`.
    - hazards: `SELECT source, MAX(fetched_at), MAX(event_date), COUNT(*) FROM live_hazards GROUP BY source`, all rows including expired ones. Map with `_HAZARD_SOURCES = {"gdacs": "gdacs", "eonet": "nasa_eonet"}` (registry key → `live_hazards.source`).
    - corpus: `SELECT MAX(ingested_at), MAX(SUBSTR(date,1,10)), COUNT(*) FROM reports`, opened as `sqlite3.connect(f"file:{path}?mode=ro", uri=True)` and keyed to `reliefweb`.
  - **Store routing:** `reliefweb` → corpus; `_HAZARD_SOURCES` keys → hazards; every other key → indicators.
  - **Probe errors:** a probe that raises `sqlite3.Error` or `OSError` adds its store name (`indicators`, `hazards` or `corpus`) to `unavailable_stores`, and its sources get `never`.
  - **Age:** `max(0, int((now - _parse_utc(fetched)).total_seconds()))`. An unparseable timestamp means no fetch.
  - **Ledger overlay:** `failing` when `source_state(key)` returns `last_attempt_status` in `{STATUS_FAILED, STATUS_PARTIAL}`. `last_error_class` comes from the state, or `""`. Any exception from the ledger means no overlay.

- [ ] **Step 4: Run to verify pass**
Run: `python -m pytest tests/test_freshness.py tests/test_datasources.py -q`
Expected: PASS.

- [ ] **Step 5: Docs** — the `docs/DATA_SOURCES.md` "Freshness SLA" section, as listed under Files.

- [ ] **Step 6: Verify and commit**
Run: `ruff check . && ruff format --check . && python -m pytest tests/ -q`
Expected: ruff clean; only the 17 baseline failures.

```bash
git add datasources/registry.py datasources/freshness.py tests/test_freshness.py docs/DATA_SOURCES.md
git commit -m "feat(freshness): per-source freshness verdicts from the sync clock"
```

---

### Task 2: `GET /api/status/sources` + `/status` freshness table

**Files:**
- Modify: `blueprints/public_bp.py` (new route `/status/sources`; the blueprint prefix is `/api`)
- Modify: `blueprints/site_bp.py` (`status_page`)
- Create: `tests/test_status_sources.py`
- Modify: `tests/test_security_surface.py` (existing `/status` test keeps passing; no change expected)

**Interfaces:**
- Consumes: `freshness.cached_snapshot()`, `freshness.reset_cache()` and the snapshot shape from Task 1.
- Produces: `GET /api/status/sources`, public with no auth, returning `200` and the snapshot JSON with header `Cache-Control: public, max-age=60`. When `cached_snapshot` raises, the response is `200` with `{"generated_at": "", "sources": [], "unavailable_stores": ["freshness"]}`. `/status` HTML gains a "Data freshness" table: Source (label), Tier, Status, Last fetched (age), Latest observation. It also links to `/api/status/sources`.

- [ ] **Step 1: Write the failing tests.** Use the `client` fixture pattern from `tests/test_security_surface.py`. Monkeypatch `datasources.freshness.cached_snapshot` to return `SNAP`, one `fts` entry with status `stale`, `age_s` 345600 and label `OCHA FTS`.

```python
def test_status_sources_is_public_json(client, monkeypatch):
    resp = client.get("/api/status/sources")
    assert resp.status_code == 200 and resp.get_json()["sources"][0]["status"] == "stale"
    assert resp.headers["Cache-Control"] == "public, max-age=60"

def test_status_sources_entry_keys_are_whitelisted(client, monkeypatch):
    # real snapshot over empty tmp stores (indicators.configure(tmp)); no monkeypatch of cached_snapshot
    entry_keys = {"source", "label", "tier", "status", "fetched_at", "age_s", "ttl_s",
                  "hard_max_age_s", "latest_observation", "records", "last_error_class"}
    body = client.get("/api/status/sources").get_json()
    assert body["sources"] and all(set(e) == entry_keys for e in body["sources"])
    assert "http" not in json.dumps(body)

def test_status_sources_degrades(client, monkeypatch):
    def boom(**k): raise RuntimeError("x")
    monkeypatch.setattr(freshness, "cached_snapshot", boom)
    body = client.get("/api/status/sources").get_json()
    assert body["sources"] == [] and body["unavailable_stores"] == ["freshness"]

def test_status_page_renders_freshness_table(client, monkeypatch):
    html = client.get("/status").data.decode()
    assert "Data freshness" in html and "OCHA FTS" in html and "stale" in html
    assert "/api/status/sources" in html and "/api/health" in html

def test_status_page_escapes_labels(client, monkeypatch):
    # entry label "<script>x</script>" -> rendered as &lt;script&gt;
```

- [ ] **Step 2: Run to verify failure**
Run: `python -m pytest tests/test_status_sources.py -q`
Expected: FAIL (404 on `/api/status/sources`; table missing).

- [ ] **Step 3: Implement.**
  - **Escaping:** escape every cell with `html.escape`.
  - **Age column:** `<1 h`, `N.N h` below 48 h, else `N d`. An empty `fetched_at` shows `—`.
  - **Degraded page:** when the snapshot raises, the page keeps the existing links and shows "Freshness unavailable".
  - **Route name:** import `freshness` inside the view, so tests can monkeypatch `datasources.freshness.cached_snapshot`. Name the view `api_status_sources`.

- [ ] **Step 4: Run to verify pass**
Run: `python -m pytest tests/test_status_sources.py tests/test_security_surface.py -q`
Expected: PASS.

- [ ] **Step 5: Verify and commit**
Run: `ruff check . && ruff format --check . && python -m pytest tests/ -q` (baseline only)

```bash
git add blueprints/public_bp.py blueprints/site_bp.py tests/test_status_sources.py
git commit -m "feat(status): public source freshness endpoint and /status table"
```

---

### Task 3: MCP `get_index_status` freshness + alert rule + runbook

**Files:**
- Modify: `mcp_server/tools/index.py` (`get_index_status`)
- Modify: `scripts/alert_check.py` (new `check_source_freshness`, wired into `run()`; module docstring "Checks:" list gains one line)
- Modify: `tests/test_mcp_index_tools.py`, `tests/test_alert_check.py`
- Modify: `docs/SRE_RUNBOOK.md` (alert rule + `/api/status/sources`), `docs/MCP_SERVER_PLAN.md` or `docs/TOOLS.md`: wherever `get_index_status` output is documented (grep first; skip if undocumented)

**Interfaces:**
- Consumes: `freshness.source_freshness(corpus_db_path=...)` from Task 1. The MCP tool passes `settings.corpus_db_path`; `alert_check.run()` passes nothing (`config.DB_PATH`).
- Produces:
  - The `get_index_status` JSON gains `"freshness": snapshot`. When the snapshot raises, it is `{"generated_at": "", "sources": [], "unavailable_stores": ["freshness"]}`.
  - `alert_check.check_source_freshness(snapshot: dict) -> dict | None` alerts when any `tier_1_core` entry has status `stale`, as `{"key": "source_freshness", "severity": "warning", "title": "Tier-1 source past hard max age", "detail": "fts 4.0d (max 3.0d), …"}`, sorted by source. Otherwise it returns `None`. `run()` evaluates it in `try/except Exception`. On error it appends `{"key": "source_freshness", "severity": "warning", "title": "Source freshness check error", "detail": "the freshness snapshot could not be evaluated — inspect the alert_check output"}`. The result dict gains `"freshness": <alert or None>`.

- [ ] **Step 1: Write the failing tests.**

```python
# tests/test_mcp_index_tools.py
def test_index_status_reports_freshness(app_with_corpus, tmp_path):
    ind_store.configure(str(tmp_path / "indicators_fresh.db"))
    try:
        # store one fts point (fetched_at defaults to now)
        payload = _call(app_with_corpus, "get_index_status", {})
        fts = next(e for e in payload["freshness"]["sources"] if e["source"] == "fts")
        assert fts["status"] == "fresh"
    finally:
        ind_store.configure("")


# tests/test_alert_check.py
def _snap(*entries):
    return {"sources": list(entries)}


def _e(source, tier, status, age_s=0, hard=259200):
    return {"source": source, "tier": tier, "status": status, "age_s": age_s, "hard_max_age_s": hard}


def test_freshness_alert_only_for_tier1_stale():
    assert alert_check.check_source_freshness(_snap(_e("gdacs", "tier_2_context", "stale"))) is None
    assert alert_check.check_source_freshness(_snap(_e("fts", "tier_1_core", "aging"))) is None
    alert = alert_check.check_source_freshness(_snap(_e("fts", "tier_1_core", "stale", 345600)))
    assert alert["key"] == "source_freshness" and alert["detail"] == "fts 4.0d (max 3.0d)"


def test_freshness_rule_error_does_not_break_run(monkeypatch):
    # monkeypatch collect_metrics/check_health/check_backup to quiet stubs (follow tests/test_alert_check_backup.py),
    # make datasources.freshness.source_freshness raise; run(dry_run=True)
    assert out["freshness"]["title"] == "Source freshness check error"
```

- [ ] **Step 2: Run to verify failure**
Run: `python -m pytest tests/test_mcp_index_tools.py tests/test_alert_check.py -q`
Expected: FAIL on the new tests (`KeyError: 'freshness'`, `AttributeError: check_source_freshness`).

- [ ] **Step 3: Implement** to the Interfaces block. Import `freshness` lazily inside the MCP `run()` and inside `alert_check.run()`.

- [ ] **Step 4: Run to verify pass**
Run: `python -m pytest tests/test_mcp_index_tools.py tests/test_alert_check.py tests/test_alert_check_backup.py -q`
Expected: PASS.

- [ ] **Step 5: Docs** — SRE_RUNBOOK: the freshness rule, what `stale` means (sync clock past `hard_max_age_s`) and where to look (`/api/status/sources`, `/api/ingest/status`).

- [ ] **Step 6: Verify and commit**
Run: `ruff check . && ruff format --check . && python -m pytest tests/ -q` (baseline only)

```bash
git add mcp_server/tools/index.py scripts/alert_check.py tests/test_mcp_index_tools.py tests/test_alert_check.py docs/
git commit -m "feat(status): freshness in MCP get_index_status and tier-1 staleness alert"
```
