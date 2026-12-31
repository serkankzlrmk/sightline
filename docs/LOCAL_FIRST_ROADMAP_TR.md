# Local-first veri omurgası — analiz ve yol haritası

> **Historical document.** This is the draft plan (in Turkish) for the local-first data stores, most of which has since been built. For the current state see [PROJECT_STATUS.md](PROJECT_STATUS.md).

> **Durum:** taslak, onay bekliyor (2026-12-07, `main` @ `0953bc5`).
> **Kapsam:** Sightline'ın yerel depoları (`reliefweb.db`, `indicators.db`), veri
> toplama/sync süreçleri, web chat ve MCP okuma yolları.
> **Hedef:** İstek yolu (chat + MCP) normalde yalnızca yerel depodan, milisaniyeler
> içinde okusun; dış API'lere arka planda, bütçeli ve izlenebilir sync ile gidilsin;
> yeni kaynaklar ve topluluk katkıları standart bir adapter + kalite kapısıyla bağlansın.
> **İlk uygulama planı:** [`docs/superpowers/plans/2026-12-07-faz1-pr1-provenance.md`](superpowers/plans/2026-12-07-faz1-pr1-provenance.md)

İlgili sözleşmeler: [DATA_INTEGRATION_PLAN.md](DATA_INTEGRATION_PLAN.md) (tier'lar),
[DATA_MODEL.md](DATA_MODEL.md) (depolar), [DATA_QUALITY.md](DATA_QUALITY.md) (kapılar).

---

## 1. Mevcut durum analizi

### 1.1 Depolar ve önbellekler

| Depo | İçerik | Not |
|---|---|---|
| `reliefweb.db` | `reports`, `chunks`, `chunks_fts` (FTS5, porter, **contentful**: metin iki kez saklanıyor) | ~5.1k rapor / 232k chunk. Saklama süresi `config.CORPUS_RETENTION_DAYS=180`; DATA_MODEL.md hâlâ 90 gün diyor (doküman kayması). |
| `indicators.db` | `indicator_points` + `v_latest_indicator` + A04 run ledger (`source_runs`, `source_run_pages`, `source_leases`, `source_cursors`) + `live_hazards` | Lease, cursor, sayfa bazında atomik commit ve retry altyapısı **zaten var**, ama yalnızca FTS ve WFP kullanıyor. |
| Chroma | `reliefweb_chunks` | Corpus'un **%5.1**'i (11.806 / 232.123), 2026-08-22'den beri donuk. |
| İstemci önbellekleri | HDX `SimpleCache` (24 sa. metadata / 15 dk. overview), GDACS 15 dk., FTS 1 sa., UNHCR/WB/IMF 24 sa. … | Hepsi **süreç içi bellekte**: web, MCP ve ingest süreçleri arasında paylaşılmıyor; restart ve `max_requests=1000` recycle ile siliniyor. |

### 1.2 Hangi araç nereden okuyor?

**MCP (`mcp_server/tools/`)** — owner kararı D4 gereği "index-only":

| Araç | Okuma yolu |
|---|---|
| `search_evidence`, `list_reports`, `get_report`, `browse_corpus` | Yerel `reliefweb.db` (FTS5 BM25, `mode=ro`) |
| `get_funding_and_displacement`, `list_indicators` | Yerel `indicators.db` (`v_latest_indicator` / `read_points`) |
| `list_sitreps`, `get_sitrep`, `build_sitrep_bundle` | Yerel `output/` + corpus + indicators |
| **`get_country_brief`** | **Local (Dec 2026).** Built with `generate_country_summary(local_only=True)`: GDACS alerts from `live_hazards`, stored indicators attached, HDX/World Bank only from a still-fresh cached summary. No upstream calls and no artifact write. |

**Web chat (`agent/relief_agent.py`, ~60 araç)** — sayısal soruların çoğu canlı:

| Grup | Araçlar | Okuma yolu |
|---|---|---|
| Yerel sayılar | `query_indicators`, `indicator_availability` | `indicators.db`. **Ama `agent/prompts/system_base.md` bu araçlardan hiç bahsetmiyor**; yönlendirme tablosu sayıları canlı HDX/FTS/UNHCR'ye gönderiyor. |
| Yerel rapor içeriği | `get_sitrep_summary`, `get_report_full_content` | Yerel SQLite fast-path → API fallback (zaten read-through deseni, geri yazmıyor) |
| Yerel "bilgi tabanı" | `search_knowledge_base` | **Chroma (%5.1 kapsama)**. MCP aynı soruyu FTS5 ile %100 corpus üzerinde cevaplıyor, yani iki yüzey aynı corpus'tan farklı sonuç veriyor. |
| Canlı ReliefWeb | `search_sitreps`, `search_disasters*`, `get_latest_headlines`, `get_recent_updates_summary`, `download_and_read_full_pdf` … | ReliefWeb API (appname kotası ~1000/gün) |
| Canlı sayısal | `hdx_get_*` ×8, `fts_get_*` ×2, `unhcr_*` ×4, `idmc_displacement`, `ifrc_appeals`, `who_*`, `imf_*`, `worldbank_*` ×2 | Dış API + süreç içi TTL |
| Canlı telemetri | `gdacs_*` ×2, `eonet_events`, `firms_get_fires` | Dış API (aynı veri `live_hazards` tablosunda zaten var) |
| Sorgu-özel canlı | `weather_*` ×3, `osm_query_nearby`, `fx_*` ×2, `news_*` ×3, `acled_*` ×2, `giews_*` ×2 | Dış API (ülke-bazlı dataset değil) |

**Kritik çakışma:** Chat'in canlı çektiği sayıların çoğu yerelde zaten var:

| Canlı araç | Yerel karşılık (`indicator_points` / `live_hazards`) | Yerel tazelik |
|---|---|---|
| `hdx_get_refugees`, `hdx_get_idps` | `hdx_refugees_hosted/origin`, `hdx_idps_total`, `hdx_returnees_total` | haftalık, 30 öncelikli ülke |
| `hdx_get_funding`, `fts_get_funding_plan/gap` | `fts_requirements_revised/original` | günlük, 33 ülke + REG |
| `hdx_get_ipc_phases` | `ipc_phase3_plus_population` (`ipc_hapi`) | haftalık |
| `hdx_get_wfp_food_prices` | `wfp_price_*` | haftalık, 10 ülke |
| `unhcr_population` | `unhcr_*` | haftalık |
| `idmc_displacement` | `idmc_*` | haftalık |
| `gdacs_get_alerts`, `eonet_events`, `firms_get_fires` | `live_hazards` | günlük (telemetri için yetersiz) |

**HDX darboğazı:** `hdx_get_country_overview` tek çağrıda 9 HAPI endpoint'ine
fan-out yapıyor. Süreç başına 60 istek/dk sınırlayıcıyla bu, tüm kullanıcılar için
dakikada ~6–7 overview demek. Web, MCP (`get_country_brief`) ve ingest süreçlerinin
her biri ayrı sınırlayıcı tuttuğu için upstream'e giden gerçek hız bunların toplamı.

### 1.3 Mevcut sync süreci

Tek zamanlayıcı: `sightline-daily-ingest` konteynerinde `scripts/daily_scheduler.sh`
(06:00 UTC, catch-up mantıklı kabuk döngüsü).

| Kaynak | Komut | Sıklık | Run ledger | Kapsam |
|---|---|---|---|---|
| OCHA FTS | `datasources.ingest --source fts` | günlük | ✅ pilot | yıl planları |
| GDACS + EONET + USGS (+FIRMS) | `datasources.hazards --refresh` | günlük | ❌ | global |
| HDX displacement | `--source hdx` | haftalık (Pazar) | ❌ | 30 ülke |
| UNHCR population | `--source unhcr` | haftalık | ❌ | öncelikli ülkeler |
| IDMC GIDD | `--source idmc` | haftalık | ❌ | — |
| IOM DTM (remote MCP) | `--source dtm --countries …` | haftalık | ❌ | 18 ülke istenir, 12'si veri döner |
| WFP fiyatları (HAPI) | `--source wfp_prices` | haftalık | ✅ | 10 ülke |
| IPC Phase 3+ (HAPI) | `datasources.ipc_hapi --refresh` | haftalık | ❌ | varsayılan liste |
| ReliefWeb corpus | `scripts/daily_ingest.py --date <dün>` + purge | günlük | ❌ (marker dosyası + `ingest_status.json`) | tümü |
| ACLED, WB, WHO, IMF, IFRC, News, Weather, OSM, FX | — | **sync yok, yalnızca canlı** | — | — |

Manuel yollar: `scripts/backfill_ingest.py`, admin `POST /api/ingest/daily`, chat
araçları `ingest_report_from_api` / `ingest_reports_batch`, `prepare_corpus.py` /
`build_fts_index.py`.

### 1.4 Tespit edilen boşluklar

| # | Boşluk | Kanıt |
|---|---|---|
| G1 | **Provenance eksik.** `source_url` yalnızca WFP ve IPC'de var (`meta` içinde); FTS/HDX/UNHCR/IDMC/DTM'de yok. `reference_period` kolon değil. `ingested_at` her upsert'te eziliyor (fiilen "fetched_at" ama yazma zamanıyla ayrışmıyor). `sightline_read.indicators.series()` `meta` ve `ingested_at`'i atıyor, bu yüzden MCP `get_funding_and_displacement` ne URL ne çekim zamanı döndürüyor. | `datasources/ingest.py`, `sightline_read/indicators.py:31` |
| G2 | **ReliefWeb penceresi `date.original` = dün.** Sonradan yayımlanan ama orijinal tarihi daha eski raporlar hiç alınmıyor; cursor yok. Rapor başına ayrı detay çağrısı yapılıyor. | `scripts/daily_ingest.py:73` |
| G3 | Telemetri (`live_hazards`) günde bir yenileniyor; chat GDACS'a yine canlı gidiyor. | `daily_scheduler.sh` |
| G4 | 8 sync kaynağından yalnızca 2'si ledger'da: `/api/ingest/status` ve `source_fetch_health` kapısı geri kalanları göremiyor (`DEFAULT_INSTRUMENTED_SOURCES=("fts",)`). | `datasources/source_runs.py:77` |
| G5 | Registry kayması: `ipc_hapi` registry'de yok (`ipc` hâlâ `integrated=False`). DATA_SOURCES.md `iom_dtm`/`idmc`/`ifrc_go`'yu hem entegre hem "declared" listeliyor. HDX limiti registry'de 10/dk, config'de 60/dk. | `datasources/registry.py` |
| G6 | **Arama sıcak yolu:** `index_status()` her `search_evidence` çağrısında `chunks` ve `chunks_fts` üzerinde iki `COUNT(*)` çalıştırıyor. Benchmark (§4.1): 232k chunk'ta ~70 ms, 1M chunk'ta ~318 ms, yani aramanın kendisinden daha pahalı. | `sightline_read/corpus.py:112` |
| G7 | Chat KB araması Chroma'da (%5.1), MCP FTS5'te (%100). | `reliefweb_api/reliefweb.py:1307` |
| G8 | Önbellekler, rate limit ve circuit breaker süreç-içi; süreçler arası upstream bütçesi yok. | `hdx_client.SimpleCache`, `agent/tool_resilience.py` |
| G9 | `/status` statik HTML; kaynak tazeliği hiçbir yerde herkese açık değil. | `blueprints/site_bp.py:84` |

---

## 2. Local-first mimari ve fallback tasarımı

### 2.1 İlkeler

1. **İstek yolu yerelden okur.** Hedef: sayısal okuma p95 < 50 ms, kanıt araması
   p95 < 300 ms (bugünkü ölçekte).
2. **Tek okuma sözleşmesi.** Chat, MCP, harita ve Proposal Studio aynı
   `sightline_read` çözümleyicisinden okur. MCP ve Proposal zaten okuyor; chat okumuyor.
3. **Kanonik veriyi yalnızca ingest yolu yazar** (DATA_MODEL.md kuralı korunur).
   Read-through yazımları da aynı adapter → kalite kapısı → ledger hattından geçer
   (`run kind = on_demand`); yan kapı yok.
4. **Her kayıt provenance ve tazelik taşır** (§2.3).
5. **MCP index-only kalır (D4).** MCP'de veri yok veya bayatsa bu canlı çağrıya değil,
   bir *talep sinyaline* (demand) dönüşür; sync worker birkaç dakika içinde doldurur.
   → **Onayınız gereken karar 1.**

### 2.2 Çözümleyici (resolver)

```
sightline_read.local_first.resolve(dataset, country_iso3, *, surface, max_age=None) -> Resolution
Resolution = {points[+provenance], served_from: local|local_stale|live|none,
              freshness: {fetched_at, age_s, ttl_s, status}, warnings, demand_enqueued}
```

`dataset`, registry'deki kaynağın bildirdiği bir veri kümesidir (ör. `hdx.displacement`
→ `hdx_idps_total`, `hdx_refugees_*`, `hdx_returnees_total`). Her dataset bir `ttl`
(tazelik SLA'sı) ve bir `hard_max_age` taşır.

| Yerel durum | Web chat | MCP |
|---|---|---|
| Taze (`age < ttl`) | `local` | `local` |
| Bayat (`ttl ≤ age < hard_max`) | `local_stale` + demand (stale-while-revalidate) | aynı |
| Çok bayat (`age ≥ hard_max`) | bütçe varsa `live`, yoksa `local_stale` | `local_stale` + yüksek öncelikli demand |
| Yok | bütçe varsa `live` (single-flight → kapı → yaz → servis et), yoksa `none` + demand | `none` + demand ("sync kuyruğunda, ~N dk") |
| Upstream hata / circuit açık | `local_stale` veya `none`, açık gerekçeyle | aynı |

- **Single-flight:** `(source, scope)` başına mevcut `source_leases` tablosu kısa TTL'le
  (≈30 sn) kullanılır. Aynı anda gelen ikinci istek kısa süre bekleyip sonucu veya bayat
  veriyi alır. Süreçler arası çalışır.
- **Paylaşılan bütçe:** `sync_state.db` içinde upstream başına token bucket; `sync` ve
  `interactive` şeritleri ayrı (ör. HDX 60/dk → 40 sync + 20 interaktif). İstek yolunun
  küçük yazımları büyük ingest transaction'larıyla aynı dosyada çakışmasın diye ayrı dosya.
- **Kapsam kontrolü:** Yerel depo ülke toplamlarını tutuyor. Admin1 kırılımı veya
  demografi gibi ayrıntı istendiğinde resolver bunu "kapsam dışı" sayar ve aracın canlı
  yoluna düşer. Yerel toplam yanlışlıkla ayrıntılı cevap gibi sunulmaz.
- **Local-first'e alınmayanlar:** Weather, OSM, News, FX, GIEWS sorgu-özel; ülke-dataset
  değiller. Bunlar canlı kalır, Faz 2'de yalnızca paylaşılan HTTP yanıt önbelleği alır.
  ACLED lisansı yeniden dağıtımı kısıtlıyor; lisans kontrolüne kadar yerel depoya ve
  MCP'ye alınmaz. → **Onayınız gereken karar 2.**

### 2.3 Provenance sözleşmesi (her kayıtta zorunlu)

| Alan | Anlam | Kural |
|---|---|---|
| `source` | registry anahtarı (`fts`, `hdx`…); corpus için yayıncı + kanal | registry'de olmalı |
| `source_url` | kayıt veya dataset düzeyinde atıf URL'si | `https`, boş olamaz, ≤ 2048 karakter, kimlik bilgisi parametresi içeremez (`app_identifier`, `api_key`, `token`…) |
| `reference_period` | `{start, end}`: gözlemin geçerli olduğu dönem | ISO tarih, `start ≤ end`; anlık değerde `start = end = as_of_date` |
| `fetched_at` | upstream'in en son teyit edildiği an (UTC) | ISO 8601 + TZ; gelecekte en fazla 5 dk saat kayması |

İki saat ayrı tutulur: **`fetched_at` TTL'i ve sync'i sürer**, **`reference_period` /
`as_of_date` ise kullanıcıya "veri eski" uyarısını sürer**. DATA_QUALITY.md'deki
"gözlem tazeliği ve indirme sağlığı birleştirilmez" kuralının devamı.

`live_hazards` bu alanların karşılıklarını zaten tutuyor (`url`, `event_date`,
`fetched_at`). `reports` için de karşılıklar var: `url`, `date`, `ingested_at`. Okuma
katmanı her üçünü de aynı `provenance` şekline çevirir. Şema değişikliği yalnızca
`indicator_points` için gerekiyor.

### 2.4 TTL tablosu (varsayılan; registry'de kaynak başına)

| Dataset | `ttl` | `hard_max_age` | Gerekçe |
|---|---|---|---|
| `live_hazards` (GDACS/EONET/USGS) | 1 sa. | 6 sa. | erken uyarı |
| OCHA FTS | 24 sa. | 72 sa. | planlar sık revize ediliyor |
| HDX displacement, UNHCR, IDMC, DTM, IPC | 7 gün | 30 gün | yayın sıklığı aylık–yıllık |
| WFP fiyatları | 7 gün | 21 gün | aylık seriler |
| ReliefWeb corpus | 1 sa. (artımlı) | 24 sa. | yeni raporlar |
| World Bank, IMF, WHO (ileride) | 30 gün | 90 gün | yıllık seriler |

---

## 3. Periyodik arka plan sync pipeline'ı

### 3.1 Mimari

- Tek sync worker olarak `sightline-daily-ingest` konteyneri kalır (yeni altyapı,
  Celery veya Redis yok).
- `daily_scheduler.sh` içindeki sabit günlük/haftalık bloklar yerine 5 dakikada bir
  `python -m datasources.sync run-due --max-runtime 240` çalışır. Corpus purge ve WAL
  checkpoint günlük kalır.
- Yeni paket `datasources/sync/`:
  - `adapter.py` — protokol (§4.3)
  - `runner.py` — `run_fts_source` / `run_wfp_prices_source`'taki ledger mantığının
    genelleştirilmiş hâli (lease, cursor, sayfa commit'i, retry)
  - `schedule.py` — cadence, cursor, demand ve backoff'tan "vadesi gelen" iş listesi;
    06:00 sürü etkisine karşı jitter
  - `budget.py` — süreçler arası token bucket
  - `deadletter.py` — dead-letter ve yeniden sürme (re-drive)

### 3.2 Kaynak bazında artımlı strateji

| Kaynak | Artımlılık / cursor | Cadence | Scope |
|---|---|---|---|
| HDX HAPI (displacement, IPC, WFP) | Ülke başına en yeni `reference_period_end` cursor'u; `payload_sha256` aynıysa yazma atlanır. HAPI'nin dönem filtreleri adapter PR'ında doğrulanacak. | 7 gün (WFP 7 gün, IPC 7 gün) | `country=XXX` |
| OCHA FTS | Yıl scope'u; değişmemiş payload kısa devre. İleride `flows` uç noktası. | 24 sa. | `year=YYYY` |
| UNHCR population | `year` cursor'u; yeni yıl yayımlanınca ileri | 7 gün | `country=XXX` |
| IOM DTM (MCP) | Ülke başına `round` cursor'u; yeni round = yeni nokta (round'lar toplanmaz) | 7 gün | `country=XXX` |
| IDMC | IDU: olay tarihi cursor'u (günlük); GIDD: yıl (aylık kontrol) | 24 sa. / 30 gün | `global` |
| ReliefWeb | **`date.created` cursor'u**, artan sıralı, 100'lük sayfalar. Liste çağrısında `body`/`file` alanları da istenir, böylece rapor başına detay çağrısı gerekmez (~30 çağrı/gün, kota 1000). `date.changed` ile revize raporlar yeniden chunk'lanır. | 1 sa. | `global` |
| GDACS / EONET / USGS | Aktif olay snapshot'ı, `event_key` upsert, süresi dolan purge | 1 sa. | `global` |

### 3.3 Rate limit koruması ve hata toleransı

- **Bütçe:** Upstream başına token bucket (`sync_state.db`, `BEGIN IMMEDIATE` ile atomik).
  Sync ve interaktif şeritler ayrı. `Retry-After` başlığına uyulur.
- **Eşzamanlılık:** Kaynak/scope başına 1 (lease); worker genelinde 2–3.
- **Retry:** Mevcut `call_with_retries` aynı run içinde sınırlı ve backoff'lu dener
  (`rate_limit`, `server`, `network`, `timeout`). Run'lar arasında scope bazlı backoff
  uygulanır: `next_attempt_at = now + min(base·2^failures, 24 sa.)`.
- **İzolasyon:** Ülke-scope sayesinde tek ülkenin hatası kaynağın tamamını düşürmez.
- **Dead-letter:** `source_dead_letters(source, scope, run_key, page_index, error_class,
  error_detail, payload_sha256, attempts, first/last_failed_at, status)`. K ardışık kalıcı
  hata veya tümü reddedilen bir sayfa buraya düşer; diğer scope'ları bloklamaz.
  `python -m datasources.sync redrive --source hdx --scope country=SDN`.
- **Tazelik göstergeleri:** `datasources/freshness.py` kaynak başına
  `fresh | aging | stale | failing | never` durumu, `last_success_at`, en yeni gözlem,
  açık dead-letter sayısı.
- **`/status` entegrasyonu:** Herkese açık `GET /api/status/sources` (sırsız; yalnız hata
  *sınıfı*, 60 sn önbellek). `/status` sayfasında tablo. MCP `get_index_status`
  içinde tazelik. `scripts/alert_check.py`'ye "tier_1 kaynak `hard_max`'ı aştı" kuralı.

---

## 4. Veritabanı ölçekleme ve yeni kaynak standardı

### 4.1 Ölçümler (sentetik, bu konteynerde)

Script'ler: `fts_bench.py` (corpus şemasını birebir taklit eder: contentful ve
external-content karşılaştırması) ve `ind_bench.py` (gerçek `datasources.indicators`
modülüyle). Chunk ~600 karakter, Zipf sözcük dağılımı, "sıcak" terim chunk'ların ~%19'unda.

| Chunk | DB | `index_status` (2× COUNT) | Sıcak terim BM25 | Sıcak + ülke filtresi | Nadir terim |
|---|---|---|---|---|---|
| 232k (bugün) | 363 MB | ~72 ms | 60 ms | 44 ms | 0.2 ms |
| 232k, external-content | 224 MB (−38%) | ~63 ms | 50 ms | 37 ms | 0.2 ms |
| 1M | 1.56 GB | ~318 ms | 263 ms | 173 ms | 2.5 ms |
| 1M, external-content | 965 MB (−38%) | ~297 ms | 243 ms | 186 ms | 3.1 ms |

External-content **disk/yedek boyutunu** küçültüyor, gecikmeyi neredeyse
değiştirmiyor. Gecikmeyi düşürecek olanlar `index_status` önbelleği ve sıcak terimlerde
aday kümesini sınırlamak.

`indicators.db`: 500k satırda `latest(country_iso3=…)` 5.7 ms; SQLite filtreyi view'ın
içine itiyor. **Sayısal depo ölçek sorunu değil.**

**Okuma:** Maliyet, eşleşen chunk sayısıyla doğrusal artıyor. 50k rapor (~2.3M chunk)
ölçeğinde sıcak terim araması ~0.6 sn, `index_status` ~0.7 sn olur. Yani G6 ve
external-content gibi düzeltmeler olmadan p95 hedefi tutmaz; düzeltmelerle SQLite
rahatça yeter.

### 4.2 SQLite ne zamana kadar yeter, Postgres ne zaman gerekir?

**SQLite + FTS5/WAL yeterli (bugün → ~50k rapor / ~2–3M chunk)** şu şartla:
- `index_status` önbelleklenir (G6);
- `chunks_fts` external-content'e geçer (`content='chunks'`, ~%40 küçük);
- ülke filtresi JSON `LIKE` yerine `report_countries(report_id, iso3)` tablosu ve
  indeksiyle yapılır;
- her ingest batch'inden sonra `INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')`;
- okuyucu pragmaları: `mmap_size`, `cache_size`, `temp_store=MEMORY`, `PRAGMA optimize`;
- sıcak terim gecikmesi hâlâ yüksekse iki aşamalı arama (önce rapor düzeyi, sonra chunk).

Evidence depolarında tek yazar ingest olduğu için yazma çakışması yok.

**Postgres'e geçiş tetikleyicileri (biri yeter):**

| # | Tetikleyici | Ölçüm |
|---|---|---|
| T1 | Birden fazla uygulama host'u veya HA ihtiyacı (SQLite ağ dosya sisteminde güvenli değil) | mimari karar |
| T2 | Faz 3 optimizasyonlarından sonra `search_evidence` p95 > 300 ms | `mcp_events` latency |
| T3 | Corpus > ~5M chunk veya `reliefweb.db` > ~30–50 GB (yedek/geri yükleme RTO'yu aşar) | backup manifest |
| T4 | İstek yolu yazımlarında `SQLITE_BUSY` / kilit bekleme > %0.1 | errors.db |
| T5 | Tam kapsamlı semantik arama ihtiyacı (pgvector) ve Chroma'nın emekliye ayrılması | owner kararı |
| T6 | Eşzamanlı yazan topluluk staging iş yükleri | — |

**Önemli nüans:** Çoklu worker veya çoklu host'a geçerken duvara **ilk** toslayan
evidence depoları değil, istek-durumu depoları olacak: `chats.db`, `mcp_events.db`
kota/burst sayaçları, rate limit'ler, bellekteki job/nonce'lar (SYSTEM_DESIGN §15).
Postgres/Redis göçü bunlarla başlamalı. Evidence depoları en sona kalır. Faz 3'te tüm
SQL'i `datasources/store.py` + `sightline_read` arkasına toplayan bir repository
katmanı bu göçü depo-depo yapılabilir hâle getirir.

### 4.3 Adapter / plugin standardı

Registry tek bildirim noktası kalır. `SourceSpec`'e şu alanlar eklenir: `citation_url`,
`adapter` (modül yolu), `cadence`, `freshness_ttl`, `hard_max_age`, `licence`,
`redistribution` (`open | attribution | restricted`). `restricted` kaynaklar MCP'den
servis edilmez (ACLED, Cloudflare Radar NC).

```python
class SourceAdapter(Protocol):
    key: str  # == registry key

    def scopes(self) -> Iterable[str]: ...  # "country=SDN", "year=2026", "global"
    def fetch_page(self, scope: str, cursor: str, http: HttpClient) -> FetchedPage:
        ...
        # raw payload, next_cursor, fetched_at, source_url; ağ erişimi YALNIZCA burada

    def normalize(self, page: FetchedPage) -> NormalizeResult:
        ...
        # saf fonksiyon: points + rejects; fixture ile test edilir
```

**Kontrat test kiti** (her adapter için parametrik): anahtar registry'de var; tier
registry ile aynı; fixture'dan çıkan her nokta kapıdan geçiyor; provenance tam;
`normalize` iki kez çalışınca aynı business key'ler çıkıyor (idempotans);
`normalize` ağa çıkmıyor.

### 4.4 Veri kalite kapısı (validation gate)

| Katman | Kural | Sonuç |
|---|---|---|
| 1. Şema | Mevcut `_validated_values` (tier, measure, ISO3, tarih, p-code) | reject |
| 2. Provenance | §2.3 | reject |
| 3. Semantik | Sayısal değerde `unit` zorunlu; stock/flow–birim uyumu; sayımlar negatif olamaz; NaN/inf olamaz | reject |
| 4. Makullük | Önceki değere göre ×10 veya ÷10 sıçrama; ülke nüfusunu aşan sayım | **quarantine** (servis edilmez, admin onayı) |
| 5. Tier disiplini | Adapter registry tier'ı dışında yazamaz | reject |

Reject'ler ledger'da sayılır (bugün de öyle). Bir sayfanın tamamı reddedilirse sayfa
dead-letter'a düşer. Quarantine için `indicator_quarantine` tablosu.

**Topluluk katkıları:** Güvenilmeyen kod çalışma anında yüklenmez; katkı PR ile gelir.
Yeni adapter `integrated=False` başlar, fixture'larla CI'da kontrat testinden geçer,
ilk üretim run'ları quarantine/tier_2'de kalır ve maintainer terfi ettirir. Lisans ve
atıf alanları zorunludur. Kod yazmayanlar için `csv_dataset` jenerik adapter'ı:
YAML manifest ile sütunlar `IndicatorPoint`'e eşlenir.
`datasources/adapters/_template.py` ve CONTRIBUTING bölümü eklenir.

---

## 5. Aşamalı uygulama planı

Her PR tek başına deploy edilebilir, ek (additive) şema değişikliği yapar, geri
alınabilir ve yeni davranış gerektiğinde flag arkasındadır.

### Faz 1 — Provenance ve local-first okuma (≈2–3 hafta)

| PR | Kapsam | Bağımlılık | Risk |
|---|---|---|---|
| **1.1 Provenance sözleşmesi** ← *ilk PR* | `indicator_points` v2 göçü (`source_url`, `reference_period_start/end`, `fetched_at`), kapıda provenance kontrolü, 7 adapter'ın URL/dönem doldurması, `citation_url` + `ipc_hapi` registry kaydı, okuma katmanında `provenance` bloğu | — | düşük (additive) |
| 1.2 Tazelik + `/status` | `datasources/freshness.py`, registry'de `freshness_ttl` / `hard_max_age`, `GET /api/status/sources`, `/status` tablosu, MCP `get_index_status` tazeliği | 1.1 | düşük |
| 1.3 Corpus sıcak yol | `index_status` önbelleği; chat `search_knowledge_base` → `sightline_read.corpus.search` (FTS5, %100 kapsama, flag `CHAT_KB_BACKEND=fts`); prompt güncellemesi — *Durum: uygulandı; varsayılan `CHAT_KB_BACKEND=fts`, `chroma` geri dönüş için duruyor; `index_status` 300 sn önbellekli (`CORPUS_INDEX_STATUS_TTL_S`)* | — (1.1 ile paralel) | düşük–orta (cevap içeriği değişir → eval) |
| 1.4 Local-first chat sayıları | `sightline_read/local_first.py` resolver; 10 sayısal/telemetri chat aracının (§1.2 çakışma tablosu) yerel-önce sarmalanması; yerel yoksa bugünkü canlı yol; yönlendirme prompt'u `query_indicators`'ı öne alır; flag `LOCAL_FIRST_TOOLS`; `scripts/tool_usage_report.py` (obs.db'den canlı/yerel oranı, p50/p95) ile önce/sonra ölçümü — *Durum 1.4b: 10 araç (fonlama: `hdx_get_funding`, `fts_get_funding_*`; telemetri: `gdacs_get_alerts`, `eonet_events`), flag `LOCAL_FIRST_TOOLS` (varsayılan kapalı), ölçüm `scripts/tool_usage_report.py`* | 1.1, 1.2 | orta (eval + flag ile kademeli) |

**Faz 1 çıkış kriteri:** Chat sayısal sorularının ≥ %80'i yerelden servis edilir;
`hdx_get_*` canlı çağrı sayısı ≥ %70 düşer; her sayısal yanıtta `source_url` ve
`fetched_at` vardır; `/status` kaynak tazeliğini gösterir.

### Faz 2 — Sync omurgası (≈3–4 hafta)

| PR | Kapsam |
|---|---|
| 2.1 | Adapter protokolü ve jenerik ledger runner. FTS ve WFP buna taşınır (davranış korunur, mevcut testler yeşil kalır). |
| 2.2 | HDX, UNHCR, IDMC, IPC ve DTM adapter + ülke-scope + ledger'a taşınır; tüm kaynaklar "instrumented" olur. |
| 2.3 | `sync run-due` zamanlayıcı (cadence + jitter); hazards saatlik; `daily_scheduler.sh` sadeleşir. |
| 2.4 | ReliefWeb artımlı sync: `date.created` cursor'u, saatlik, liste çağrısında tam alanlar, ledger. |
| 2.5 | Paylaşılan upstream bütçesi, single-flight ve demand kuyruğu. Chat canlı fallback'i kapıdan geçerek geri yazar; MCP yalnızca demand üretir. |
| 2.6 | Dead-letter + re-drive CLI + admin görünümü + tazelik alarmları. |

**Faz 2 çıkış kriteri:** 8 kaynağın tamamı ledger'da; hazards ≤ 1 sa. taze; ReliefWeb
geç yayımlanan raporları kaçırmıyor; upstream 429 oranı ölçülüyor ve %1'in altında.

### Faz 3 — Ölçek ve topluluk (≈4+ hafta)

| PR | Kapsam |
|---|---|
| 3.1 | Corpus şema ölçeği: external-content FTS5, `report_countries`, pragmalar, `optimize`, CI'da benchmark kapısı (`scripts/bench_corpus.py`). |
| 3.2 | Kalite kapısı v2 (semantik + makullük + quarantine) ve adapter kontrat test kiti. |
| 3.3 | Topluluk adapter şablonu, `csv_dataset` manifest adapter'ı, CONTRIBUTING, `redistribution` alanının MCP'de uygulanması. |
| 3.4 | Standardın kanıtı olarak yeni kaynaklar: ACAPS, UCDP, Copernicus EMS. |
| 3.5 | Repository katmanı ve Postgres hazırlık notu; T1/T4 tetiklenirse önce istek-durumu depoları taşınır. |

### Riskler

| Risk | Azaltım |
|---|---|
| Şema göçü üç süreçte (web, MCP, ingest) yarışabilir | `BEGIN IMMEDIATE` içinde `PRAGMA table_info` kontrolü; "duplicate column" toleransı; yalnızca additive; eski image ek kolonları yok sayar |
| Rollback'te eski image provenance'sız satır yazar | Okuma tarafı registry `citation_url`'üne düşer ve `provenance_complete=false` işaretler; backfill idempotent, tekrar çalıştırılabilir |
| Local-first bayat veriyi güncelmiş gibi gösterir | Her yanıtta `fetched_at` ve `reference_period`; prompt kuralı; flag'li kademeli açılış; `scripts/eval_agent.py` önce/sonra |
| HDX canlı satırları ile yerel toplamların anlamı farklı | Resolver kapsam kontrolü: ayrıntı istenirse canlı yol |
| Lisans (ACLED, Cloudflare NC) | `redistribution` alanı; kısıtlı kaynak MCP'ye çıkmaz |
| Disk (50k rapor ≈ 3–5 GB, yedekler ×14) | external-content −%40; deploy'daki 2 GiB min-free kapısı izlenir |

### Onayınız gereken kararlar

1. **MCP index-only kalsın mı (D4)?** Öneri: evet. MCP'de veri yoksa canlıya çıkmak
   yerine demand kuyruğu ve "sync bekleniyor" cevabı.
2. **ACLED yerel depoya/MCP'ye alınmasın mı?** Öneri: lisans kontrolüne kadar canlı ve
   yalnızca chat'te.
3. **Chat KB araması Chroma'dan FTS5'e geçsin mi (PR 1.3)?** Öneri: evet, flag ile.
   Chroma'nın akıbeti (DATA_MODEL "pending owner decision") ayrıca karara bağlanabilir.
4. **Doküman kaymaları** (90/180 gün saklama, HDX limiti, DATA_SOURCES listesi):
   PR 1.1/1.2 içinde düzeltilsin mi? Öneri: evet, ilgili PR'da.
