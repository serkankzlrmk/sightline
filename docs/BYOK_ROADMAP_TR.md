# Sightline — BYOK + SIWC + Hibe Premium Uygulama Planı (Adım Adım)

**Tarih:** 28 Kasım 2026 · **Öncül:** [BYOK_FEASIBILITY_TR.md](BYOK_FEASIBILITY_TR.md) fizibilite çalışması
**Onaylanan ürün kararları:** Premium = admin davet/hibe (ödeme altyapısı YOK) · Anahtarsız kayıtlı kullanıcı = günlük sınırlı kota · Reklam = genel ad network (AdSense vb.) · Hedef kitle: global, insani yardım özelinde · Banner yalnızca BYOK/SIUC/kotalı segmentlerde.

---

## 1. Hedef Ürün Tanımı — Erişim Matrisi

| Segment | LLM kimlik kaynağı | Modeller | Limit | Banner reklam |
|---|---|---|---|---|
| Misafir (anonim) | Sunucu anahtarı (GUEST_MODEL) | 1 ucuz önizleme modeli | 3 mesaj (mevcut davranış) | ✅ |
| Kayıtlı, anahtarsız (free) | Sunucu anahtarı | flash-tier ucuz model | **Günlük mesaj kotası** (örn. 20; `.env`'de ayarlanabilir) | ✅ |
| Kayırlı, **BYOK** | **Kullanıcının API anahtarı** (OpenRouter → sonra OpenAI/Anthropic/Gemini doğrudan) | Anahtarının sağlayıcılarının kataloğu | Fair-use (concurrency guard kalır, günlük token kotası KALDIRILIR) | ✅ |
| Kayıtlı, **SIWC bağlı** | Kullanıcının **ChatGPT plan usage** (OAuth, API key yok) | SIWC katalog izinleri | Kullanıcının ChatGPT'de belirlediği haftalık % limit | ✅ |
| **Premium (admin hibe)** | Sunucu anahtarı + premium modeller | Tam katalog | Yüksek kota | ❌ (reklamsız) |
| Admin | Sunucu anahtarı | Tam katalog | Sınırsız | ❌ |

**Prensipler:** (1) Sunucu anahtarlı segmentlerde maliyet her zaman kota/rol ile sınırlı; (2) BYOK/SIWC segmentlerinde sunucu maliyeti ~0 (model çağrıları kullanıcıda); (3) premium hibe = mevcut Firebase `premium` rolü, ödeme sistemi bu fazda YOK; (4) misafir önizlemesi (3 mesaj) dönüşüm hunisi olarak korunur.

---

## 2. Mimari Çekirdek: Credential Router

Tek bir soyutlama, üç giriş yolunu aynı chat motoruna bağlar:

```
/agent/chat  ──►  resolve_credential(uid, role)
                     │  öncelik: SIWC bağlantısı → BYOK anahtarı → rol premium → free kota → guest
                     ▼
              CredentialContext { source: server|byok|siwc,
                                  provider, base_url, api_key|token,
                                  model_map, capabilities (tools/vision/streaming),
                                  hata semantiği }
                     ▼
              build_chat_model(ctx)  ──►  mevcut relief_agent döngüsü
                     │                      (araçlar, bellek, citation, obs/eval DEĞİŞMEZ)
                     ▼
              usage kaydı: token + credential source etiketi
```

**Yeni parçalar (kod tarafında):**
1. **`agent/credentials.py`** — `resolve_credential()` + `CredentialContext`. `config._LLM_*` global alanları, ctx gelmezse fallback olarak kalır (cron/sitrep pipeline'ları ve admin akışları sunucu credential'ında çalışmaya devam eder).
2. **`blueprints/helpers.py`'e yeni tablolar:**
   - `user_llm_credentials (uid, provider, key_ciphertext, key_last4, added_at, status, last_validated_at)` — AES-256-GCM, master key: yeni `.env` değişkeni `CREDENTIAL_MASTER_KEY`; plaintext anahtar asla loglanmaz (log-scrubbing helper + test).
   - `user_siwc_connections (uid, plan_tier, connected_at, last_used_at, status)` — token'lar **şifrelenmiş** ve OpenAI'nin SIWC kurallarına göre saklanır.
   - `daily_quota` mevcut `rate_limits` tablosunun yanına free-kota politikası (`helpers._check_and_increment_rate_limit` zaten rol bazlı — BYOK/SIWC için "unlimited_msg" politika satırı).
3. **`agent/model_catalog.py`** — statik `CHAT_MODELS` dict'i, sağlayıcı uyumluluk etiketli kataloğa taşınır (`config.provider_model_name` mapping korunur). `/api/chat/models` endpoint'i artık **credential context'e göre filtrelenmiş** katalog döner: OpenRouter anahtarı olan kullanıcı tüm kataloğu, Gemini anahtarı olan yalnızca `google/*` modelleri, SIWC bağlı kullanıcı SIWC izinli modelleri görür.
4. **`build_chat_model()` imzası** — opsiyonel `credential` parametresi (geriye dönük uyumlu; `config` fallback). OpenAI/Anthropic/Gemini doğrudan anahtarlar için sağlayıcı base_url+model adaptasyonları.
5. **İkincil çağrı yönlendirme (kritik maliyet detayı):** bir kullanıcı mesajı bugün birden fazla model çağrısı tetikliyor — ana döngü + `memory.retrieval_gate` + `memory.consolidation` + soru üretimi. BYOK/SIWC'de **tüm per-user çağrılar** kullanıcı credential'ından gider (sunucu maliyeti gerçekten 0 olsun); sunucu segmentinde bugünkü gibi merkezî ucuz modelde kalır. Politika tablosu `agent/credentials.py`'de.
6. **Hata semantiği:** `401/403` → "anahtar geçersiz, Settings'e git" (in-chat inline panel); `402` → bakiye bitti; `429` → sağlayıcı limit; SIWC: `subscription_sharing_usage_limit_exceeded/unavailable` → "haftalık ChatGPT kullanım limitin doldu" + plan değiştirme bağlantısı. Her biri `_log_event`'e credential-source ile kaydedilir.

**Saklama güvenliği (LibreChat pattern, [fizibilite §3](BYOK_FEASIBILITY_TR.md#3-sightline-mimarisinde-mevcut-durum-ve-seçenekler)):** anahtarlar sunucuda şifreli (AES-256-GCM, env'den türetilmiş master key). Neden lokal-first (TypingMind pattern) değil: Sightline'ın ajan döngüsü (LangGraph + ChromaDB + MCP araçları + memory) sunucu tarafında akıyor; anahtarın tarayıcıda kalması tüm ajan yeteneğini kaybettirir. Şifreli sunucu saklama, mevcut mimariyle uyumlu tek yol.

---

## 3. Fazlar

> Süreler tek geliştirici eşdeğeri kaba tahmindir; "acele etmeyelim, kaliteli" ilkesine göre her fazın **kabul kriterleri** tamamlanmadan sonraki faza geçilmez.

### Faz 0 — Ön hazırlık (paralel, maliyetsiz, ~1 hafta)
1. **SIWC interest formu doldurun** ([openai.com/form/sign-in-with-chatgpt-interest](https://openai.com/form/sign-in-with-chatgpt-interest/)) — Sightline bulutta barındırıldığı için ChatGPT plan usage için OpenAI partner onayı zorunlu. Onay gelmezse Faz 2 flag arkasında bekler; plan BYOK çekirdeğine endekslidir.
2. **AdSense publisher başvurusu** — `/ads.txt` route'u zaten hazır ve `GOOGLE_ADSENSE_CLIENT` env'ini bekliyor ([seo_bp.py:2023](../blueprints/seo_bp.py#L2023)); publisher ID atanınca ads.txt otomatik yayınlanır. İçerik politikası uyumu (insani yardım içeriği) başvurudan önce kontrol edilmeli.
3. **Hukuki metinler:** Privacy/Terms'e (a) kullanıcı API anahtarının şifreli saklandığı, (b) reklam ve consent, (c) KVKK/GDPR aydınlatma bölümleri. Global kitle olduğundan EEA consent (CMP) gerekecek — Faz 3'te teknik karşılığı var.
4. Erişim matrisi (yukarıda) son onay — kota sayıları (misafir 3, free günlük 20, premium X) `.env`'den yönetilecek şekilde parametrize.

### Faz 1 — Credential Router + OpenRouter BYOK (çekirdek, ~2–3 hafta)
> **DURUM (28 Kasım 2026): KODU TAMAMLANDI** — `agent/credentials.py`, `blueprints/credentials_bp.py`, `/agent/chat` + `/api/chat/models` entegrasyonu, memory ikincil çağrı yönlendirmesi, chat UI "AI Key" paneli, 22 yeni test; 470 test + ruff + eslint + build yeşil. Kalan: gerçek OpenRouter anahtarıyla canlı uçtan uca test + deploy (kral ile birlikte).

**Neden önce OpenRouter:** Sightline zaten `LLM_PROVIDER=openrouter` üzerinden çalışıyor ([config.py:262-266](../config.py#L260-L327)) → tek bir "OpenRouter key" alanıyla 300+ modele BYOK, en düşük entegrasyon riskiyle en geniş katalog.

İş kalemleri:
- `agent/credentials.py` + DB migration (`user_llm_credentials`) + crypto helper'lar + log scrubbing.
- Settings → "AI Bağlantısı" UI: anahtar ekle / test et (1 token'lık doğrulama isteği) / sil; last4 gösterimi; "anahtarınız AES-256 ile şifrelenir" açıklaması.
- `/agent/chat`'e credential resolution + model katalog filtresi; `_log_event` ve `observability` kayıtlarına `credential_source` etiketi.
- BYOK/SIWC segmentinde günlük mesaj kotası kaldırılır; `_user_agent_busy` + `_chat_sem` concurrency guard'ları (kapasite koruması) aynen kalır.
- İkincil çağrı yönlendirme (memory gate/consolidation) credential context'inden beslenir.

**Kabul kriterleri:**
1. Mevcut **eval seti sunucu credential'ında önceki skorlarla aynı** çalışır (regression yok) — [docs/EVALUATION.md](EVALUATION.md) akışı referans.
2. BYOK ile uçtan uca bir ajan dönüşü: araç çağrıları + bellek + citation + usage + obs kayıtları eksiksiz.
3. Güvenlik testi: anahtar DB'de ciphertext, tüm log çıkışlarında plaintext görünmüyor (otomatik grep testi CI'da).
4. `401/402/429` hata UX'i; anahtar silindiğinde free-kota segmentine sorunsuz düşüş.
5. Mevcut misafir ve premium akışları byte-byte aynı ( rol matrisi regression testi).

### Faz 1b — Doğrudan sağlayıcı anahtarları (~1–2 hafta, Faz 1'den sonra)
OpenAI (`platform.openai.com`), Anthropic (`console.claude.com`), Gemini (`aistudio.google.com`) anahtarlarını da aynı UI'dan kabul et; `model_catalog` sağlayıcı bazlı filtreleme + `build_chat_model` provider adaptasyonları. Claude Max/Ultra abonelerine "aylık API kredinizi buraya bağlayabilirsiniz" notu ([fizibilite §2.2](BYOK_FEASIBILITY_TR.md#22-anthropic-claude--abonelik-getirme-yok-byok-var) — tek resmi "üyelik kredisi" yolu).

### Faz 2 — Sign in with ChatGPT (onay sonrası, feature flag arkasında, ~1–2 hafta)
- OIDC/OAuth 2.0 PKCE akışı, dinamik client registration; `user_siwc_connections` (token şifreli).
- Model çağrı adaptörü: `POST /v1/responses` (`store:false`, `stream:true` zorunlu). **Doğrulama görevi:** LangChain ChatOpenAI'nin responses API + **function calling** desteği; olmazsa ince bir adaptör katmanı. Preview kısıtları (`temperature`, `max_output_tokens` yok) ajan prompt ayarlarına uyarlanmalı; Sightline'ın araç döngüsü client-side olduğundan SIWC'in "hosted MCP yok" kısıtı bizi etkilemez (araçlar bizim sunucuda koşar).
- `subscription_sharing_*` hata kodları UX'i + kullanıcıya "ChatGPT Settings → Usage'dan haftalık limit belirleyebilirsin" yönlendirmesi.
- Marka uyumu: OpenAI/SIWC UI-UX guideline'larına (buton stili, "Sign in with ChatGPT" isimlendirme) uygun entegrasyon.
- **Risk:** onay süresi belirsiz; reddedilirse Faz 2 iptal, BYOK+hibe premium yeterli kalır.

### Faz 3 — Reklam katmanı (~1 hafta)
- Banner slot'ları: chat arayüzünde sabit yerleşim (üst şerit / yan panel) — **SSE stream'e ve mesaj akışına asla müdahale etmez**, async yüklenir, layout shift yok.
- Segment kuralı: misafir + free-kota + BYOK + SIWC → banner; premium + admin → reklamsız (backend'te flag ile).
- Consent: EEA kullanıcıları için CMP (Google CMP / certified partner) — kişiselleştirilmemiş reklam default.
- `GOOGLE_ADSENSE_CLIENT` env set edilince ads.txt otomatik aktif; marka güvenliği: AdSense kategori/blok listeleri insani bağlama uygun ayarlanır (felaket/çatışma içeriği yanında hassasiyet).
- Ölçüm: admin analytics'e impression/revenue + segment bazlı DAU (BYOK oranı, kota tükenen oranı — conversion sinyali).

### Faz 4 — Dinamik MCP + sürekli özellik akışı
> **DURUM (28 Kasım 2026): ÇEKİRDEK TAMAMLANDI** — `MCP_SERVERS_JSON` config kaydı (kod değişikliği olmadan yeni sunucu), `reload_mcp_tools()` + reload hook'ları, `relief_agent.resync_mcp_tools()` (ekleme/kaldırma senkronu, model re-bind), `GET /api/admin/mcp/status` + `POST /api/admin/mcp/reload` (wait parametreli), 10 yeni test. Kalan: admin panelinde reload butonu UI (isteğe bağlı).

Bugün MCP sunucuları startup'ta yükleniyor ([mcp_integration.py:29-43](../mcp_integration.py#L29-L43)). Hedef: **yeni MCP/özellik = konfigürasyon, kod değişikliği değil.**
- ✅ MCP sunucu tanımları env/config'den registry'ye (`MCP_SERVERS_JSON`); admin `POST /api/admin/mcp/reload` endpoint'i mevcut `_mcp_ready_event` pattern'iyle hot-reload.
- ✅ Yetenek matrisi: her MCP aracı `credential source` + rol için izin etiketi taşır (örn. Brave Search sunucu API anahtarlıdır → BYOK kullanıcısında da sunucu anahtarımızla çalışır, maliyeti düşük tutmak için günlük limit korunur).
- Yeni özellikler feature flag arkasında kademeli; eval setine yeni modeller/araçlar eklendikçe otomatik koşulur (aşağıda).

### Faz 5 — Kalite güvencesi ve sürdürme (sürekli)
- **Eval sürekliliği:** `model_catalog`'a giren her yeni model için eval seti koşulmadan katalogda "stable" işaretlenmez ([obs_bp /eval/run](../blueprints/obs_bp.py#L193) altyapısı hazır); BYOK kullanıcıların fiilen kullandığı modeller için kalibrasyon sıraları beslenir.
- **Maliyet panosu:** sunucu anahtarlı segmentlerin (misafir + free-kota + premium) günlük $ takibi obs kayıtlarından; kota sayıları veriye göre ayarlanır.
- **Güvenlik audit (her sürüm):** anahtar log scrubbing testi, credential endpoint erişim kontrolleri, şifreli depo backup'ının da şifreli olduğu.
- **Growth döngüsü:** "anahtarını getir" dönüşüm hunisi (kota tükenen kullanıcının BYOK'a geçme oranı) admin analytics'te izlenir.

---

## 4. Riskler ve Açık Doğrulamalar

| # | Risk / belirsizlik | Etki | Mitigasyon |
|---|---|---|---|
| 1 | SIWC partner onayı geciker/gelmez | "ChatGPT üyeliğiyle kullan" özelliği ertelenir | Faz 2 feature flag arkasında; çekirdek değer BYOK ile sağlanır; formu Faz 0'da gönder |
| 2 | `/v1/responses` + function calling + LangChain uyumu doğrulanmadı | SIWC adaptör emeği artar | Faz 2 başında 1 günlük teknik spike |
| 3 | AdSense onayı içerik politikasına takılabilir | Faz 3 ertelenir | ads.txt + env altyapısı hazır; reklam olmadan da model ayakta (maliyet kullanıcıda) |
| 4 | BYOK anahtar güvenliği ihlali | güven/trust krizi, hukuki yük | AES-256-GCM + log scrubbing + audit testleri; anahtar yalnız LLM çağrısında deşifre |
| 5 | EEA/GDPR: reklam consent + anahtar saklama bildirimi | uyum riski | Faz 0 hukuk kalemi + Faz 3 CMP |
| 6 | Merkezî sunucu anahtarında Gemini **free tier** kullanımı EEA'da tüketici servisine yasak ([fizibilite §2.3](BYOK_FEASIBILITY_TR.md#23-google-gemini--abonelik-getirme-yok-api-anahtar-en-salam-yol)) | hukuki risk | Sunucu segmenti paid modeller (OpenRouter/paid) üzerinden; free-tier'ı yalnız BYOK kullanıcının kendi anahtarında bırakır |
| 7 | Kota sayıları yanlış kalibre → sunucu faturası sürprizi | maliyet | Faz 5 maliyet panosu + `.env` hızlı ayar; hard token ceiling free segmentte |

## 5. Hemen Yapılacaklar (bu hafta)

1. ✅ Erişim matrisi ve faz planı bu dokümanla sabitlendi.
2. 🔲 **SIWC interest formu** — siz doldurun (5 dk).
3. 🔲 **AdSense başvurusu** — publisher ID alınıp `GOOGLE_ADSENSE_CLIENT` env'ine yazılmak üzere bekletilir.
4. 🔲 Hukuki metin taslakları (Privacy/Terms güncellemesi).
5. 🔲 Faz 1'in teknik spike'ı: `agent/credentials.py` iskeleti + `user_llm_credentials` migration taslağı + OpenRouter key ile uçtan uca deneme chat.

> Sonraki adım önerisi: Faz 1'e yeşil ışık yaktığınızda iskeleti kodlamaya başlarız — her iş kalemi ayrı testle, acceptance kriterleri CI'da.
