# Faz 1 / PR 1.1 — Indicator provenance contract Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `source_url`, `reference_period_start/end` and `fetched_at` first-class, validated and served on every `indicator_points` row.

**Architecture:** A new pure module `datasources/provenance.py` resolves and validates the four fields (adapter value first, registry `citation_url` fallback). `datasources/indicators.py` gains an additive v2 migration (4 columns, one-time backfill from `meta`/`ingested_at`), validates provenance on every write and keeps rejecting invalid points loudly. Adapters fill record-level URLs and periods. The read layer (`sightline_read.indicators.series`, chat `query_indicators`, MCP `list_indicators`) serves a `provenance` shape with a legacy fallback.

**Tech Stack:** Python 3.12+, SQLite (WAL), pytest, ruff.

**Spec:** [`docs/LOCAL_FIRST_ROADMAP_TR.md`](../../LOCAL_FIRST_ROADMAP_TR.md) §2.3 (provenance contract), §1.4 G1/G5, §5 Faz 1 PR 1.1.

## Global Constraints

- Schema changes are additive only: `ALTER TABLE indicator_points ADD COLUMN <name> TEXT NOT NULL DEFAULT ''`. No column drops or renames, no NOT NULL without a default.
- Migration version is `2`, name `indicator_provenance`, recorded in `schema_migrations` and `PRAGMA user_version=2`.
- Invalid points are rejected (counted and logged), never silently coerced. This is the existing `store_points` rule.
- `source_url`: `https` only, non-empty netloc, ≤ 2048 chars, and no query key (case-insensitive) in `{app_identifier, appname, api_key, apikey, key, token, access_token, password, secret, client_secret}`.
- `reference_period_start ≤ reference_period_end`, both `YYYY-MM-DD`; if not given, both default to `as_of_date`. A future end date is allowed (FTS plan years).
- `fetched_at`: ISO 8601. A naive value is treated as UTC. Stored as `YYYY-MM-DDTHH:MM:SS+00:00`. If not given, it defaults to the write timestamp. Values more than 300 s ahead of the write timestamp are rejected.
- `datasources/provenance.py` must not import `datasources.indicators` (no import cycle). It raises `ValueError`, which `indicators.py` re-raises as `IndicatorValidationError`.
- No network access in tests. `ruff check .` and `ruff format --check .` must pass.
- Existing stored source keys must not change (`ipc_hapi` stays `ipc_hapi`, map layers depend on keys).

## Review Focus

1. **Rollback writes:** an older image writes rows with `''` provenance after the migration. The read path must fall back (`citation_url`, `as_of_date`, `ingested_at`) and flag `provenance_complete=False`. Covered by `test_series_falls_back_for_legacy_rows` (Task 4).
2. **Migration race:** web, MCP and ingest open `indicators.db` at the same time. One finds the columns present while `user_version` is still 1, and it must not fail. Covered by `test_migration_tolerates_existing_columns` (Task 2).
3. **Credential leak via URL:** the HDX app identifier or ReliefWeb appname ends up in `source_url`. It must be rejected, and the HDX/UNHCR adapters must never build such a URL. Covered by `test_credential_query_param_rejected` (Task 1) and `test_hdx_points_carry_endpoint_url_without_credentials` (Task 3).
4. **Naive timestamps:** a legacy or adapter value like `2026-12-01T00:00:00` has no timezone. It must normalize to `+00:00` and not be rejected. Covered by `test_fetched_at_naive_is_utc` (Task 1).
5. **Future plan periods:** FTS `year=2027` plans fetched in 2026 must be accepted. Covered by `test_future_reference_period_end_accepted` (Task 1).

---

### Task 1: Provenance rules + registry citation URLs

**Files:**
- Create: `datasources/provenance.py`
- Modify: `datasources/registry.py` (`SourceSpec.citation_url`, values for all specs, new `ipc_hapi` spec)
- Test: `tests/test_provenance.py` (new)

**Interfaces:**
- Produces:
  - `CREDENTIAL_QUERY_KEYS: frozenset[str]`
  - `validate_source_url(url: str) -> str` (stripped URL; raises `ValueError`)
  - `resolve_source_url(source: str, url: str) -> str` (point URL else `get_source(source).citation_url`, then validated; `ValueError` when both are empty)
  - `resolve_reference_period(as_of_date: str, start: str, end: str) -> tuple[str, str]`
  - `resolve_fetched_at(fetched_at: str, now: str) -> str`
  - `provenance_block(row: Mapping[str, Any]) -> dict` returning `{"source", "source_url", "reference_period": {"start", "end"}, "fetched_at", "provenance_complete"}`. Read-side only: it never raises, fills from `citation_url` / `as_of_date` / `ingested_at`, and sets `provenance_complete` true only when all four stored columns are non-empty.
  - `SourceSpec.citation_url: str = ""`

- [ ] **Step 1: Write the failing tests** in `tests/test_provenance.py`:

```python
from datasources import provenance as pv
from datasources.registry import SOURCES, get_source
import pytest


def test_https_url_accepted():
    assert (
        pv.validate_source_url(" https://fts.unocha.org/plans/1/summary ") == "https://fts.unocha.org/plans/1/summary"
    )


@pytest.mark.parametrize("url", ["", "http://x.org/a", "ftp://x.org", "https:///nohost", "https://x.org/" + "a" * 2050])
def test_invalid_url_rejected(url):
    with pytest.raises(ValueError):
        pv.validate_source_url(url)


@pytest.mark.parametrize("q", ["app_identifier=abc", "APPNAME=sightline", "api_key=1", "token=t", "Key=k"])
def test_credential_query_param_rejected(q):
    with pytest.raises(ValueError, match="credential"):
        pv.validate_source_url(f"https://hapi.humdata.org/api/v2/x?location_code=SDN&{q}")


def test_registry_citation_is_fallback():
    assert pv.resolve_source_url("fts", "") == get_source("fts").citation_url


def test_unknown_source_without_url_rejected():
    with pytest.raises(ValueError):
        pv.resolve_source_url("not_a_source", "")


def test_reference_period_defaults_to_as_of():
    assert pv.resolve_reference_period("2026-11-30", "", "") == ("2026-11-30", "2026-11-30")


def test_reference_period_start_after_end_rejected():
    with pytest.raises(ValueError):
        pv.resolve_reference_period("2026-11-30", "2026-12-01", "2026-11-01")


def test_future_reference_period_end_accepted():
    assert pv.resolve_reference_period("2026-12-07", "2027-01-01", "2027-12-31") == ("2027-01-01", "2027-12-31")


def test_fetched_at_defaults_to_now():
    assert pv.resolve_fetched_at("", "2026-12-07T10:00:00+00:00") == "2026-12-07T10:00:00+00:00"


def test_fetched_at_naive_is_utc():
    assert pv.resolve_fetched_at("2026-12-01T00:00:00", "2026-12-07T10:00:00+00:00") == "2026-12-01T00:00:00+00:00"


def test_fetched_at_future_rejected():
    with pytest.raises(ValueError):
        pv.resolve_fetched_at("2026-12-07T10:06:00+00:00", "2026-12-07T10:00:00+00:00")


def test_every_source_has_https_citation_url():
    for spec in SOURCES:
        assert spec.citation_url.startswith("https://"), spec.key
        pv.validate_source_url(spec.citation_url)


def test_ipc_hapi_registered_as_integrated_tier1():
    spec = get_source("ipc_hapi")
    assert spec and spec.integrated and spec.tier == "tier_1_core" and spec.measure_type == "stock"


def test_provenance_block_legacy_row_falls_back():
    row = {
        "source": "fts",
        "source_url": "",
        "reference_period_start": "",
        "reference_period_end": "",
        "fetched_at": "",
        "as_of_date": "2026-12-31",
        "ingested_at": "2026-12-06T06:00:00+00:00",
    }
    block = pv.provenance_block(row)
    assert block["source_url"] == get_source("fts").citation_url
    assert block["reference_period"] == {"start": "2026-12-31", "end": "2026-12-31"}
    assert block["fetched_at"] == "2026-12-06T06:00:00+00:00"
    assert block["provenance_complete"] is False
```

- [ ] **Step 2: Run to verify failure**

Run: `python -m pytest tests/test_provenance.py -q`
Expected: FAIL (`ModuleNotFoundError: datasources.provenance`).

- [ ] **Step 3: Implement `datasources/provenance.py`** with the Interfaces signatures, using `urllib.parse.urlsplit` / `parse_qsl` and `datetime.fromisoformat` (`Z` accepted). Use these exact error messages: `"source_url must be https"`, `"source_url contains a credential parameter: <key>"`, `"no source_url and no registry citation_url for source <key>"`, `"reference_period start after end"`, `"fetched_at is in the future"`.

- [ ] **Step 4: Extend the registry.** Add `citation_url: str = ""` to `SourceSpec`. Give every spec its provider's public https landing page. Exact values for the indicator/corpus writers:

| key | citation_url |
|---|---|
| `reliefweb` | `https://reliefweb.int/` |
| `fts` | `https://fts.unocha.org/` |
| `hdx` | `https://data.humdata.org/` |
| `wfp_vam` | `https://data.humdata.org/organization/wfp` |
| `unhcr_population` | `https://www.unhcr.org/refugee-statistics/` |
| `idmc` | `https://www.internal-displacement.org/database/` |
| `iom_dtm` | `https://dtm.iom.int/` |
| `ipc_hapi` (new) | `https://www.ipcinfo.org/` |
| `gdacs` | `https://www.gdacs.org/` |
| `eonet` | `https://eonet.gsfc.nasa.gov/` |

Add `SourceSpec(key="ipc_hapi", label="IPC Phase 3+ (via HDX HAPI)", category="statistics", tier="tier_1_core", measure_type="stock", docs_url="https://hapi.humdata.org/docs", auth_env=("HDX_APP_IDENTIFIER",), integrated=True, citation_url="https://www.ipcinfo.org/", notes="National IPC/CH Phase 3+ population, current analysis, via HDX HAPI.")`. Leave the declared `ipc` entry unchanged.

- [ ] **Step 5: Run to verify pass**

Run: `python -m pytest tests/test_provenance.py tests/test_datasources.py tests/test_new_sources.py -q`
Expected: PASS.

- [ ] **Step 6: Commit**

```bash
git add datasources/provenance.py datasources/registry.py tests/test_provenance.py
git commit -m "feat(datasources): provenance rules and registry citation URLs (+ipc_hapi spec)"
```

---

### Task 2: Indicator store v2 — columns, migration, validated writes

**Files:**
- Modify: `datasources/indicators.py` (`IndicatorPoint`, `_ensure_schema`, `_validated_values`, `_upsert_values`, `store_points`, `store_points_with_ledger`, `business_key`)
- Modify: `tests/test_datasources.py:325` (`legacy_src` point gets `source_url="https://example.org/legacy"`; this is a contract change, not a weakened assertion)
- Test: `tests/test_indicator_provenance.py` (new)

**Interfaces:**
- Consumes: `resolve_source_url`, `resolve_reference_period`, `resolve_fetched_at` (Task 1).
- Produces:
  - `IndicatorPoint` gains `source_url: str = ""`, `reference_period_start: str = ""`, `reference_period_end: str = ""`, `fetched_at: str = ""`
  - `_validated_values(point: IndicatorPoint, now: str | None = None) -> dict` (adds the 4 keys)
  - `backfill_provenance(conn: sqlite3.Connection) -> dict` returning `{"fetched_at": n, "reference_period": n, "source_url": n}` (rows updated per field; idempotent)
  - DB columns `source_url`, `reference_period_start`, `reference_period_end`, `fetched_at` on `indicator_points`; `v_latest_indicator` exposes them (it is `p.*`)

- [ ] **Step 1: Write the failing tests** in `tests/test_indicator_provenance.py`. Use the `store` fixture pattern from `tests/test_indicator_tools.py`: `monkeypatch` `indicators.db_path` to a `tmp_path` DB and call `reset_schema_cache()`.

```python
def test_store_fills_registry_citation_and_defaults(store):
    res = store.store_points([_fts_point()])  # no provenance fields set
    row = store.latest(source="fts")[0]
    assert res == {"stored": 1, "skipped": 0}
    assert row["source_url"] == "https://fts.unocha.org/"
    assert (row["reference_period_start"], row["reference_period_end"]) == (row["as_of_date"], row["as_of_date"])
    assert row["fetched_at"].endswith("+00:00")


def test_store_rejects_credential_url(store):
    p = _fts_point(source_url="https://api.hpc.tools/v2/public/plan?token=x")
    assert store.store_points([p]) == {"stored": 0, "skipped": 1}


def test_ledger_write_counts_provenance_reject(store):
    conn = store.connect()
    out = store.store_points_with_ledger(
        conn, [_fts_point(reference_period_start="2026-12-31", reference_period_end="2026-01-01")]
    )
    assert out["rejected"] == 1 and out["stored"] == 0


def test_migration_v2_adds_columns_and_backfills(tmp_path, monkeypatch):
    db = _make_v1_db(
        tmp_path,
        meta={
            "source_url": "https://hapi.humdata.org/x?location_code=SDN",
            "period_start": "2026-10-01",
            "period_end": "2026-10-31",
        },
        ingested_at="2026-11-01T06:00:00+00:00",
        source="wfp_vam",
    )
    conn = _open(db, monkeypatch)  # triggers _ensure_schema
    row = conn.execute("SELECT * FROM indicator_points").fetchone()
    assert row["fetched_at"] == "2026-11-01T06:00:00+00:00"
    assert (row["reference_period_start"], row["reference_period_end"]) == ("2026-10-01", "2026-10-31")
    assert row["source_url"] == "https://hapi.humdata.org/x?location_code=SDN"
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
    assert conn.execute("SELECT name FROM schema_migrations WHERE version=2").fetchone()[0] == "indicator_provenance"


def test_migration_backfills_registry_citation_when_meta_has_none(tmp_path, monkeypatch):
    db = _make_v1_db(tmp_path, meta={}, ingested_at="2026-11-01T06:00:00+00:00", source="fts")
    row = _open(db, monkeypatch).execute("SELECT source_url FROM indicator_points").fetchone()
    assert row["source_url"] == "https://fts.unocha.org/"


def test_migration_tolerates_existing_columns(tmp_path, monkeypatch):
    db = _make_v1_db(
        tmp_path, meta={}, ingested_at="2026-11-01T06:00:00+00:00", source="fts", pre_add_columns=True
    )  # columns exist, user_version still 1
    conn = _open(db, monkeypatch)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 2


def test_backfill_is_idempotent(store):
    store.store_points([_fts_point()])
    conn = store.connect()
    assert store.backfill_provenance(conn) == {"fetched_at": 0, "reference_period": 0, "source_url": 0}


def test_latest_view_exposes_provenance_columns(store):
    store.store_points([_fts_point(source_url="https://fts.unocha.org/plans/1/summary")])
    assert store.latest(source="fts")[0]["source_url"] == "https://fts.unocha.org/plans/1/summary"
```

Helpers in this file:
- the `store` fixture is the `datasources.indicators` module bound to `tmp_path / "indicators.db"` (monkeypatch `db_path`, call `reset_schema_cache()`);
- `_fts_point(**overrides)` returns `IndicatorPoint(source="fts", indicator="fts_requirements_revised", country_iso3="SDN", value=1.0, unit="USD", measure_type="flow", source_tier="tier_1_core", as_of_date="2026-12-31", round="1", **overrides)`;
- `_open(db, monkeypatch)` binds `db_path` to `db`, calls `reset_schema_cache()` and returns `indicators.connect()`.

`_make_v1_db` creates the pre-v2 `indicator_points` DDL (copy the current `CREATE TABLE` without the four columns) plus `schema_migrations` and sets `PRAGMA user_version=1`. Then it inserts one row. With `pre_add_columns=True` it also runs the four `ALTER TABLE` statements while leaving `user_version` at 1.

- [ ] **Step 2: Run to verify failure**

Run: `python -m pytest tests/test_indicator_provenance.py -q`
Expected: FAIL (unexpected keyword `source_url` / missing columns).

- [ ] **Step 3: Implement the migration in `_ensure_schema`.** After the existing v1 block: if `user_version < 2`, run `BEGIN IMMEDIATE`, re-read `PRAGMA table_info(indicator_points)`, add only the missing columns, call `backfill_provenance(conn)`, insert `(2, "indicator_provenance", <now>, "")` with `INSERT OR IGNORE`, set `PRAGMA user_version=2`, then commit. Treat `sqlite3.OperationalError` containing `"duplicate column name"` as already applied. `backfill_provenance` order:
  1. `fetched_at = ingested_at` where empty;
  2. reference period from `json_extract(meta,'$.period_start'/'$.period_end')`, else `as_of_date`;
  3. `source_url` from `json_extract(meta,'$.source_url')` only when it passes `validate_source_url`, else the registry `citation_url` per distinct `source` (a Python loop over `SELECT DISTINCT source`). Sources with neither keep `''` and surface as `provenance_complete=False`.

- [ ] **Step 4: Implement validated writes.** `_validated_values(point, now)` calls the three resolvers and re-raises `ValueError` as `IndicatorValidationError`. `_upsert_values` inserts the 4 columns and updates them `ON CONFLICT`. `store_points` and `store_points_with_ledger` pass their existing timestamp as `now`. The duplicate/corrected classification stays on `(value, value_text)`. `business_key(point)` keeps its return value.

- [ ] **Step 5: Update `tests/test_datasources.py:325`** to give the `legacy_src` point `source_url="https://example.org/legacy"`.

- [ ] **Step 6: Run to verify pass**

Run: `python -m pytest tests/test_indicator_provenance.py tests/test_provenance.py tests/test_datasources.py tests/test_indicator_tools.py tests/test_source_runs.py tests/test_fts_ingest_runs.py tests/test_quality_source_runs.py tests/test_scorecard.py -q`
Expected: PASS.

- [ ] **Step 7: Commit**

```bash
git add datasources/indicators.py tests/test_indicator_provenance.py tests/test_datasources.py
git commit -m "feat(indicators): v2 provenance columns, additive migration and validated writes"
```

---

### Task 3: Adapters emit record-level provenance

**Files:**
- Modify: `datasources/ingest.py` (`fts_points_and_rejects`, `unhcr_displacement_points`, `idmc_displacement_points`, `_hdx_latest_totals`, `hdx_displacement_points`, `_wfp_period_points`, `dtm_caseload_points`)
- Modify: `datasources/ipc_hapi.py` (`fetch_country_ipc_phase3_plus`)
- Test: `tests/test_indicator_ingest.py`, `tests/test_ipc_hapi.py`, `tests/test_idmc.py`, `tests/test_skills.py` (WFP)

**Interfaces:**
- Consumes: `IndicatorPoint` provenance fields (Task 2).
- Produces: `_hdx_latest_totals(call, code: str) -> tuple[str, float, int, str]`, which is `(period_end, total, rows, period_start)`. The empty result becomes `("", 0.0, 0, "")`. `period_start` is the minimum `reference_period_start[:10]` of the chosen resource's rows.

Field values per adapter (`fetched_at` is left to the write default everywhere):

| Adapter | `source_url` | `reference_period` |
|---|---|---|
| FTS | `https://fts.unocha.org/plans/{plan_id}/summary` when `plan_id`, else `""` (registry fallback) | `{year}-01-01` … `{year}-12-31` |
| UNHCR population | `https://api.unhcr.org/population/v1/population/?year={used_year}&coo_iso={code}` | `{used_year}-01-01` … `{used_year}-12-31` |
| IDMC | `""` (registry fallback) | `{year}-01-01` … `{year}-12-31` (none when `year` is 0) |
| HDX displacement | `https://hapi.humdata.org/api/v2/affected-people/{idps \| refugees-persons-of-concern \| returnees}?{location_code \| asylum_location_code \| origin_location_code}={code}`, matching the job's filter | `period_start` … `period_end` from `_hdx_latest_totals` |
| WFP | existing `meta["source_url"]` value, now also the field | existing `period_start` … `latest` |
| DTM | `""` (registry fallback) | `as_of` … `as_of` |
| IPC (HAPI) | existing `meta["source_url"]` value | `period_start` … `as_of` |

Existing `meta` keys stay as they are (consumers read them).

- [ ] **Step 1: Write the failing tests.** Use the existing fixtures/helpers in each file.

```python
# tests/test_indicator_ingest.py
def test_fts_points_carry_plan_url_and_year_period():
    pts, _ = fts_points_and_rejects([_plan(id=1234, iso3="SDN")], 2026, anchor_date="2026-12-07")
    assert {p.source_url for p in pts} == {"https://fts.unocha.org/plans/1234/summary"}
    assert {(p.reference_period_start, p.reference_period_end) for p in pts} == {("2026-01-01", "2026-12-31")}

def test_hdx_points_carry_endpoint_url_without_credentials():
    pts = hdx_displacement_points(client=_fake_hdx_client(), countries=("SDN",))
    for p in pts:
        assert p.source_url.startswith("https://hapi.humdata.org/api/v2/affected-people/")
        assert "app_identifier" not in p.source_url.lower()
        assert p.reference_period_start <= p.reference_period_end == p.as_of_date

def test_unhcr_points_carry_api_url_and_year_period(monkeypatch): ...
    # assert p.source_url == "https://api.unhcr.org/population/v1/population/?year=2025&coo_iso=SDN"
    # assert (p.reference_period_start, p.reference_period_end) == ("2025-01-01", "2025-12-31")

def test_adapters_points_all_pass_store_gate(tmp_path, monkeypatch):
    # extend test_adapters_write_into_store: every produced point is stored, skipped == 0
```

Add to `tests/test_ipc_hapi.py` the assertion `point.source_url == point.meta["source_url"]` and that `(point.reference_period_start, point.reference_period_end)` equals `(meta["period_start"], point.as_of_date)`. Add to `tests/test_idmc.py` year-period assertions. Add to the WFP test in `tests/test_skills.py` that `p.source_url == p.meta["source_url"]`. Update any existing test that unpacks `_hdx_latest_totals` to the 4-tuple.

- [ ] **Step 2: Run to verify failure**

Run: `python -m pytest tests/test_indicator_ingest.py tests/test_ipc_hapi.py tests/test_idmc.py tests/test_skills.py -q`
Expected: FAIL on the new assertions.

- [ ] **Step 3: Implement the field values** from the table above.

- [ ] **Step 4: Run to verify pass**

Run: the same command as Step 2.
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add datasources/ingest.py datasources/ipc_hapi.py tests/test_indicator_ingest.py tests/test_ipc_hapi.py tests/test_idmc.py tests/test_skills.py
git commit -m "feat(ingest): adapters emit record-level source_url and reference periods"
```

---

### Task 4: Serve provenance on read paths + docs

**Files:**
- Modify: `sightline_read/indicators.py` (`series`)
- Modify: `reliefweb_api/indicator_tools.py` (`_compact`)
- Modify: `docs/DATA_INTEGRATION_PLAN.md` §2, `docs/DATA_MODEL.md` (indicator columns table), `docs/DATA_SOURCES.md` (`ipc_hapi` row; move `iom_dtm`/`idmc`/`ifrc_go` out of "Declared")
- Test: `tests/test_sightline_read.py`, `tests/test_indicator_tools.py`, `tests/test_mcp_index_tools.py`

**Interfaces:**
- Consumes: `provenance_block(row)` (Task 1); the v2 columns (Task 2).
- Produces: each point/item from `series()` and `query_indicators` gains `source_url: str`, `reference_period: {"start": str, "end": str}`, `fetched_at: str` and `provenance_complete: bool`. The existing keys keep their names, and `_compact`'s existing `provenance` meta block is kept. MCP `get_funding_and_displacement` inherits this through `series()`. `list_indicators` reads through `indicators.read_points`, whose fixed column list hid the new columns; the final review fixed it to serve the same provenance block.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_sightline_read.py
def test_series_points_carry_provenance(indicator_store):
    pt = series(SeriesQuery(country_iso3="SDN"))["points"][0]
    assert pt["source_url"].startswith("https://")
    assert set(pt["reference_period"]) == {"start", "end"}
    assert pt["fetched_at"] and pt["provenance_complete"] is True


def test_series_falls_back_for_legacy_rows(indicator_store):
    # blank the 4 columns with a direct UPDATE (simulates a rollback-era write)
    pt = series(SeriesQuery(country_iso3="SDN"))["points"][0]
    assert pt["provenance_complete"] is False and pt["source_url"].startswith("https://")


# tests/test_indicator_tools.py
def test_query_indicators_returns_provenance(store):
    payload = json.loads(query_indicators.invoke({"country_iso3": "SDN"}))
    for item in payload["points"]:
        assert {"source_url", "reference_period", "fetched_at", "provenance_complete"} <= set(item)


# tests/test_mcp_index_tools.py (existing app_with_corpus fixture + _call helper)
def test_funding_and_displacement_points_carry_source_url(app_with_corpus):
    payload = _call(app_with_corpus, "get_funding_and_displacement", {"country_iso3": "SDN"})
    assert payload["data"]
    for item in payload["data"]:
        assert item["source_url"].startswith("https://") and item["fetched_at"]
```

If the `app_with_corpus` fixture stores no SDN indicator rows, add one there with `store_points` (FTS point, no provenance fields) so the test exercises the registry fallback.

- [ ] **Step 2: Run to verify failure**

Run: `python -m pytest tests/test_sightline_read.py tests/test_indicator_tools.py tests/test_mcp_index_tools.py -q`
Expected: FAIL on the new tests.

- [ ] **Step 3: Implement.** In `series()` and `_compact`, merge `provenance_block(row)` (minus its `source` key) into each item.

- [ ] **Step 4: Update the docs.** DATA_INTEGRATION_PLAN §2: add the four fields to the mandatory metadata block with the Global Constraints rules. DATA_MODEL: add the four columns to the `indicator_points` table and note migration v2. DATA_SOURCES: add an `ipc_hapi` row and fix the duplicated declared rows.

- [ ] **Step 5: Full verification**

Run: `ruff check . && ruff format --check . && python -m pytest tests/ -q`
Expected: ruff is clean. pytest has no new failures compared with the baseline (in an environment without `requirements-vector.txt`, only the `chromadb`-dependent tests in `test_vector_store.py`, `test_sitrep.py` and `test_country_brief_redirects_artifact_when_output_is_read_only` fail, exactly as on `main`).

- [ ] **Step 6: Commit**

```bash
git add sightline_read/indicators.py reliefweb_api/indicator_tools.py tests/test_sightline_read.py tests/test_indicator_tools.py tests/test_mcp_index_tools.py docs/DATA_INTEGRATION_PLAN.md docs/DATA_MODEL.md docs/DATA_SOURCES.md
git commit -m "feat(read): serve source_url, reference_period and fetched_at on indicator reads"
```
