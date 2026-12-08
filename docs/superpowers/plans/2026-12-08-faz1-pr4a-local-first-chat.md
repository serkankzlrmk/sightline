# Faz 1 / PR 1.4a — Local-First Chat Numbers Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Five chat tools whose answer already exists in the local indicator store (`hdx_get_idps`, `hdx_get_refugees`, `hdx_get_ipc_phases`, `unhcr_population`, `idmc_displacement`) answer country totals from `indicators.db` in milliseconds, behind the `LOCAL_FIRST_TOOLS` flag (default off). A report script measures the local vs. live share and latency from `obs.db`.

**Architecture:** A read-only resolver `sightline_read/local_first.py` maps a dataset name to registry indicators, reads the latest local points with provenance, and labels them `local` (age < TTL), `local_stale` (TTL ≤ age < hard max) or `none`. Each wrapped tool asks the resolver first; on `none`, flag off, or an explicit `detail=True` (HDX tools), it runs its existing live path unchanged. No writes, no demand queue, no shared budget (those are Faz 2).

**Tech Stack:** Python 3.12, SQLite, LangChain `@tool`, pytest, ruff.

**Spec:** `docs/LOCAL_FIRST_ROADMAP_TR.md` — §1.2 overlap table, §2.2 resolver (decision table and "kapsam kontrolü"), §5 PR 1.4 row. Builds on PR 1.1 (provenance columns) and PR 1.2 (registry `freshness_ttl_s` / `hard_max_age_s`).

## Global Constraints

- Flag `LOCAL_FIRST_TOOLS` is read from the environment at call time: empty/unset/`0`/`off` → disabled; `1`/`all`/`on` → all five tools; otherwise a comma-separated list of tool names (whitespace ignored). Default disabled: with the flag off every tool behaves byte-for-byte as before.
- Age is measured on the sync clock: `age_s = now − max(fetched_at)` over the returned points (PR 1.2 rule); the TTL/hard max come from the registry spec of the points' `source`. `as_of_date` never decides local vs. live.
- Local answers never pretend to be detailed: they carry country totals only, and the payload says so (`scope: "country_totals"` plus a `note`).
- Local payloads are JSON whose **first key is `served_from`** (so `obs.db` `tool_calls.result_preview`, truncated at 1200 chars, always shows it). Every point carries `source_url`, `reference_period`, `fetched_at` (PR 1.1 provenance).
- A resolver error (any `Exception`) must never break a tool: log it and fall back to the live path.
- No new dependencies; `ruff check . && ruff format --check .` clean (line length 120).
- Test baseline: only the 17 `chromadb`-dependent failures/errors may fail.
- Never `git add` files under `static/` (local LFS phantom diffs). Commit messages end with the session trailer lines.

**Dataset map (exact):**

| Dataset | Indicators | Wrapped tool |
|---|---|---|
| `hdx.idps` | `hdx_idps_total`, `hdx_returnees_total` | `hdx_get_idps` |
| `hdx.refugees` | `hdx_refugees_hosted`, `hdx_refugees_origin` | `hdx_get_refugees` |
| `ipc.phase3plus` | `ipc_phase3_plus_population` | `hdx_get_ipc_phases` |
| `unhcr.population` | `unhcr_refugees_origin`, `unhcr_asylum_seekers_origin`, `unhcr_idps`, `unhcr_returned_refugees`, `unhcr_returned_idps`, `unhcr_stateless`, `unhcr_ooc` | `unhcr_population` |
| `idmc.displacement` | `idmc_idps_conflict`, `idmc_idps_disaster`, `idmc_new_displacements_conflict`, `idmc_new_displacements_disaster` | `idmc_displacement` |

**Planning rulings:**
- `hdx_get_funding`, `fts_get_funding_plan/gap` stay live: the store holds requirements, not funded amounts or plan lists. `hdx_get_country_overview` stays live: it mixes local categories with conflict/national-risk ones that are not stored. Cost if wrong: those tools keep their current latency until a later slice.
- `local_stale` is served (with a warning) rather than going live: the decision table serves stale for MCP always and for chat "when there is no budget"; Faz 1 has no shared budget, and the live HDX path is what causes today's chat hangs. Cost if wrong: an answer up to `hard_max_age_s` old (30 d for HDX) with an explicit warning.
- `unhcr_population(iso3, year)` goes local only when `year == 0` or `year` equals the local points' year; `iso3 == ""` (global table) stays live. `idmc_displacement(iso3="")` (global ranking) stays live.

## Review Focus

1. **Country code casing/whitespace** (`" sdn "`): resolves like `"SDN"`; an invalid code (`"XX"`) → `none`, live path. → Task 1 `test_resolve_normalises_and_rejects_bad_codes`.
2. **Mixed fetch ages inside one dataset** (one indicator fresh, one 40 days old): age uses the newest `fetched_at`; each point still carries its own `fetched_at`. → Task 1 `test_age_uses_newest_fetch`.
3. **Resolver exception** (DB locked/missing): tool returns the live answer, no exception escapes. → Task 2 `test_resolver_error_falls_back_to_live`.
4. **Agent dedup / detail follow-up:** a local answer followed by the same tool with `detail=True` must be a different call (different args) and go live. → Task 2 `test_detail_true_goes_live`.
5. **Flag parsing** (`"hdx_get_idps, idmc_displacement"`, `"off"`, `"ALL"`): exact tools enabled, case-insensitive keywords. → Task 1 `test_enabled_parsing`.

---

### Task 1: Resolver `sightline_read/local_first.py`

**Files:**
- Create: `sightline_read/local_first.py`
- Create: `tests/test_local_first.py`

**Interfaces:**
- Consumes: `datasources.indicators.latest(*, indicator=None, country_iso3=None, source=None, tier=None, limit=200) -> list[dict]` (rows include `source, indicator, country_iso3, value, unit, as_of_date, source_tier, source_url, reference_period_start, reference_period_end, fetched_at, ingested_at`); `datasources.provenance.provenance_block(row)`, `datasources.provenance._parse_utc`; `datasources.registry.get_source(key)` (`freshness_ttl_s`, `hard_max_age_s`).
- Produces:
  - `DATASETS: dict[str, tuple[str, ...]]` — the dataset map above.
  - `TOOL_NAMES = ("hdx_get_idps", "hdx_get_refugees", "hdx_get_ipc_phases", "unhcr_population", "idmc_displacement")`
  - `enabled(tool_name: str) -> bool` — flag parsing per Global Constraints.
  - `resolve(dataset: str, country_iso3: str, *, now: datetime | None = None) -> dict` returning
    `{"served_from": "local"|"local_stale"|"none", "dataset": str, "country_iso3": str, "points": list[dict], "freshness": {"fetched_at": str, "age_s": int|None, "ttl_s": int, "hard_max_age_s": int}, "warnings": list[str]}`.
    Points: `{"indicator", "value", "unit", "as_of_date", "tier", "source", "source_url", "reference_period", "fetched_at"}` (provenance via `provenance_block`), sorted by indicator. Country: `strip().upper()`, must match `^[A-Z]{3}$` else `none` with no DB access. Unknown dataset → `ValueError`. No points → `none`. `age_s ≥ hard_max_age_s` → `none` (points still listed for diagnostics? **no** — `points: []`). `local_stale` adds warning `"Local data is older than its {ttl_h} h freshness target (fetched {fetched_at}); a refresh is pending in the next scheduled sync."` with `ttl_h = ttl_s // 3600`.
  - `local_payload(resolution: dict, *, tool: str, detail_hint: bool) -> str` — JSON string, keys in this order: `served_from, tool, scope ("country_totals"), country_iso3, dataset, points, freshness, warnings, note`. `note` = `"Country totals from Sightline's local indicator store (tier and provenance per point)."` plus, when `detail_hint`, `" For breakdowns (admin areas, demographics, per-phase rows) call this tool again with detail=true."`

- [ ] **Step 1: Write the failing tests** (`tests/test_local_first.py`; fixture: `indicators.configure(str(tmp_path / "ind.db"))`, teardown `configure("")`; seed with `indicators.store_points` and adjust `fetched_at` via direct `UPDATE`; `NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)`):

```python
def test_enabled_parsing(monkeypatch):
    for raw, tool, expected in [
        ("", "hdx_get_idps", False),
        ("off", "hdx_get_idps", False),
        ("0", "hdx_get_idps", False),
        ("ALL", "idmc_displacement", True),
        ("1", "hdx_get_refugees", True),
        ("hdx_get_idps, idmc_displacement", "idmc_displacement", True),
        ("hdx_get_idps, idmc_displacement", "hdx_get_refugees", False),
    ]:
        monkeypatch.setenv("LOCAL_FIRST_TOOLS", raw)
        assert local_first.enabled(tool) is expected


def test_resolve_local_fresh(store):  # hdx_idps_total SDN fetched NOW-1d
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "local" and r["freshness"]["age_s"] == 86400
    (p,) = r["points"]
    assert p["indicator"] == "hdx_idps_total" and p["source_url"].startswith("https://")
    assert set(p["reference_period"]) == {"start", "end"}


def test_resolve_local_stale_warns(store):  # fetched NOW-8d (hdx ttl 7d, hard 30d)
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "local_stale" and "168 h freshness target" in r["warnings"][0]


def test_resolve_past_hard_max_is_none(store):  # fetched NOW-31d
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "none" and r["points"] == []


def test_resolve_no_points_is_none(store):
    assert local_first.resolve("ipc.phase3plus", "SDN", now=NOW)["served_from"] == "none"


def test_resolve_normalises_and_rejects_bad_codes(store):
    assert local_first.resolve("hdx.idps", " sdn ", now=NOW)["country_iso3"] == "SDN"
    assert local_first.resolve("hdx.idps", "XX", now=NOW)["served_from"] == "none"


def test_age_uses_newest_fetch(store):  # idps fetched NOW-1h, returnees NOW-40d
    r = local_first.resolve("hdx.idps", "SDN", now=NOW)
    assert r["served_from"] == "local" and r["freshness"]["age_s"] == 3600
    assert len({p["fetched_at"] for p in r["points"]}) == 2


def test_unknown_dataset_raises():
    with pytest.raises(ValueError):
        local_first.resolve("nope", "SDN")


def test_local_payload_shape(store):
    body = local_first.local_payload(
        local_first.resolve("hdx.idps", "SDN", now=NOW), tool="hdx_get_idps", detail_hint=True
    )
    assert body.startswith('{"served_from":') and "detail=true" in body
    assert list(json.loads(body)) == [
        "served_from",
        "tool",
        "scope",
        "country_iso3",
        "dataset",
        "points",
        "freshness",
        "warnings",
        "note",
    ]
```

- [ ] **Step 2: Run to verify failure** — `python -m pytest tests/test_local_first.py -q` → FAIL (`ModuleNotFoundError`).
- [ ] **Step 3: Implement** to the Interfaces block. `json.dumps(..., ensure_ascii=False, separators=(",", ":"))` for `local_payload`. One `latest(country_iso3=...)` call per resolve, filtered to the dataset's indicators.
- [ ] **Step 4: Run to verify pass** — same command → PASS.
- [ ] **Step 5: Verify and commit** — `ruff check . && ruff format --check . && python -m pytest tests/ -q` (baseline only).

```bash
git add sightline_read/local_first.py tests/test_local_first.py
git commit -m "feat(read): local-first resolver for chat indicator datasets"
```

---

### Task 2: Wire the five chat tools

**Files:**
- Modify: `reliefweb_api/hdx_tools.py` (`hdx_get_idps`, `hdx_get_refugees`, `hdx_get_ipc_phases`)
- Modify: `reliefweb_api/unhcr_population_tools.py` (`unhcr_population`)
- Modify: `reliefweb_api/idmc_tools.py` (`idmc_displacement`)
- Create: `tests/test_local_first_tools.py`
- Modify: `.env.example` (document `LOCAL_FIRST_TOOLS=` with a one-line comment, next to the HDX block)

**Interfaces:**
- Consumes: Task 1 `enabled`, `resolve`, `local_payload`, dataset names.
- Produces: the three HDX tools gain a trailing parameter `detail: bool = False` documented in their docstrings ("Set detail=true for breakdowns (admin areas, demographics, per-phase rows); by default country totals may be served from Sightline's local store."). Behaviour of each wrapped tool:
  1. If `enabled(tool_name)` and not `detail` and the code argument is a non-empty string (plus the per-tool rules below): `res = resolve(dataset, code)` inside `try/except Exception` (log `warning`, treat as `none`).
  2. If `res["served_from"]` is `local` or `local_stale` → `return local_payload(res, tool=tool_name, detail_hint=<True for the HDX tools, False otherwise>)`.
  3. Otherwise run the existing live body unchanged.
  - `unhcr_population`: local only when `iso3` non-empty and (`year == 0` or every local point's `as_of_date[:4] == str(year)`); otherwise live.
  - `idmc_displacement`: local only when `iso3` non-empty.
  - Put the shared step 1–2 logic in one helper in `sightline_read/local_first.py`: `try_local(tool: str, dataset: str, code: str, *, detail_hint: bool, accept: Callable[[dict], bool] | None = None) -> str | None` (returns the payload or `None`; `accept` lets `unhcr_population` apply its year rule). Add its tests to `tests/test_local_first.py`.

- [ ] **Step 1: Write the failing tests** (`tests/test_local_first_tools.py`; seed the store as in Task 1 with fresh `hdx_idps_total` for SDN; replace the live client with a stub that records calls — e.g. `monkeypatch.setattr(hdx_tools, "get_hdx_client", lambda: stub)` where `stub.get_idps_sync` appends to a list and returns an object whose `to_dict()` gives `{"live": True}`; follow the same idea for UNHCR/IDMC clients after reading their modules):

```python
def test_flag_off_keeps_live_path(store, monkeypatch, hdx_stub):
    monkeypatch.delenv("LOCAL_FIRST_TOOLS", raising=False)
    out = hdx_tools.hdx_get_idps.invoke({"country_code": "SDN"})
    assert hdx_stub.calls == ["idps"] and "served_from" not in out


def test_flag_on_serves_local_without_live_call(store, monkeypatch, hdx_stub):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "hdx_get_idps")
    out = json.loads(hdx_tools.hdx_get_idps.invoke({"country_code": "sdn"}))
    assert out["served_from"] == "local" and hdx_stub.calls == []


def test_detail_true_goes_live(store, monkeypatch, hdx_stub):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    hdx_tools.hdx_get_idps.invoke({"country_code": "SDN", "detail": True})
    assert hdx_stub.calls == ["idps"]


def test_no_local_data_goes_live(store, monkeypatch, hdx_stub):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    hdx_tools.hdx_get_ipc_phases.invoke({"country_code": "SDN"})
    assert hdx_stub.calls == ["food_security"]


def test_resolver_error_falls_back_to_live(store, monkeypatch, hdx_stub):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    monkeypatch.setattr(local_first, "resolve", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db")))
    hdx_tools.hdx_get_idps.invoke({"country_code": "SDN"})
    assert hdx_stub.calls == ["idps"]


def test_unhcr_year_rule(store, monkeypatch, unhcr_stub):
    # seed unhcr_refugees_origin SDN as_of 2025-12-31 fresh
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    assert json.loads(unhcr_population.invoke({"iso3": "SDN"}))["served_from"] == "local"
    assert json.loads(unhcr_population.invoke({"iso3": "SDN", "year": 2025}))["served_from"] == "local"
    unhcr_population.invoke({"iso3": "SDN", "year": 2023})
    assert unhcr_stub.calls  # older year → live


def test_idmc_global_stays_live(store, monkeypatch, idmc_stub):
    monkeypatch.setenv("LOCAL_FIRST_TOOLS", "all")
    idmc_displacement.invoke({"iso3": ""})
    assert idmc_stub.calls
```

- [ ] **Step 2: Run to verify failure** — `python -m pytest tests/test_local_first_tools.py -q` → FAIL.
- [ ] **Step 3: Implement** to the Interfaces block. Existing live bodies stay as they are below the new early return.
- [ ] **Step 4: Run to verify pass** — `python -m pytest tests/test_local_first_tools.py tests/test_local_first.py tests/test_hdx_overview.py tests/test_tool_resilience.py -q` → PASS (existing HDX/tool tests unchanged).
- [ ] **Step 5: Verify and commit** — full suite + ruff (baseline only).

```bash
git add reliefweb_api/hdx_tools.py reliefweb_api/unhcr_population_tools.py reliefweb_api/idmc_tools.py sightline_read/local_first.py tests/test_local_first_tools.py tests/test_local_first.py .env.example
git commit -m "feat(chat): serve country totals local-first behind LOCAL_FIRST_TOOLS"
```

---

### Task 3: `scripts/tool_usage_report.py` (before/after measurement) + docs

**Files:**
- Create: `scripts/tool_usage_report.py`
- Create: `tests/test_tool_usage_report.py`
- Modify: `docs/LOCAL_FIRST_ROADMAP_TR.md` §5 PR 1.4 row (append a one-line status: "1.4a: 5 araç, flag `LOCAL_FIRST_TOOLS` (varsayılan kapalı), ölçüm `scripts/tool_usage_report.py`"), `docs/TOOLS.md` (a short "Local-first tools" subsection: the five tools, the flag values, `detail=true`, `served_from` in output).

**Interfaces:**
- Consumes: `obs.db` table `tool_calls(tool, status, duration_ms, result_preview, created_at REAL epoch seconds)`; `config.OBS_DB_PATH` default.
- Produces: `report(db_path: str, *, days: float = 7.0, tools: tuple[str, ...] = (), now: float | None = None) -> dict` returning `{"window_days": float, "tools": [{"tool", "calls", "errors", "error_rate", "p50_ms", "p95_ms", "local_calls", "local_share"}]}` sorted by `calls` desc then tool. A call counts as local when `result_preview` starts with `{"served_from":"local` (covers `local_stale`). Percentiles: nearest-rank on `duration_ms` (`p = sorted[ceil(q*n)-1]`), `None` when no calls. `error_rate`/`local_share` rounded to 3 decimals. Missing DB or table → `{"window_days": days, "tools": [], "error": "<ExceptionClass>"}` (never raises). CLI: `python scripts/tool_usage_report.py [--db PATH] [--days N] [--tools a,b] [--json]`; default prints an aligned text table; `--json` prints the dict. Open the DB read-only (`file:...?mode=ro`, `uri=True`).

- [ ] **Step 1: Write the failing tests**:

```python
def test_report_counts_local_share_and_percentiles(tmp_path):
    db = _obs_db(
        tmp_path,
        [  # (tool, status, duration_ms, preview, age_s)
            ("hdx_get_idps", "ok", 20, '{"served_from":"local","tool":"hdx_get_idps"}', 60),
            ("hdx_get_idps", "ok", 40, '{"served_from":"local_stale"}', 60),
            ("hdx_get_idps", "ok", 4000, '{"success":true}', 60),
            ("hdx_get_idps", "error", 9000, "Error: timeout", 60),
            ("search_sitreps", "ok", 300, "[]", 60),
            ("hdx_get_idps", "ok", 1, '{"served_from":"local"}', 10 * 86400),  # outside 7 d window
        ],
    )
    r = tool_usage_report.report(str(db), days=7, now=NOW_TS)
    idps = r["tools"][0]
    assert (idps["tool"], idps["calls"], idps["errors"], idps["local_calls"]) == ("hdx_get_idps", 4, 1, 2)
    assert (idps["p50_ms"], idps["p95_ms"], idps["local_share"], idps["error_rate"]) == (40, 9000, 0.5, 0.25)


def test_report_tool_filter(tmp_path): ...  # tools=("search_sitreps",) → only that row
def test_report_missing_db_never_raises(tmp_path):
    r = tool_usage_report.report(str(tmp_path / "none.db"))
    assert r["tools"] == [] and r["error"]


def test_cli_json(tmp_path, capsys): ...  # main(["--db", str(db), "--json"]) prints parseable JSON with "tools"
```

- [ ] **Step 2: Run to verify failure** — `python -m pytest tests/test_tool_usage_report.py -q` → FAIL.
- [ ] **Step 3: Implement** to the Interfaces block (`main(argv: list[str] | None = None) -> int`; follow the `sys.path.insert` pattern of `scripts/alert_check.py` so it runs as a script).
- [ ] **Step 4: Run to verify pass** — same command → PASS.
- [ ] **Step 5: Docs + verify + commit** — full suite + ruff (baseline only).

```bash
git add scripts/tool_usage_report.py tests/test_tool_usage_report.py docs/LOCAL_FIRST_ROADMAP_TR.md docs/TOOLS.md
git commit -m "feat(obs): tool usage report for local-first before/after measurement"
```
