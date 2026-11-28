# 👑 KRAL NOTU — Senin Yapacağın İşler (Faz 0 + Onaylar)

> **FİNAL DENETİM (28 Kasım, spor süresince):** 481 test ✓ · ruff lint ✓ · ruff format 167/167 ✓ · eslint exit 0 ✓ · frontend build ✓ (`app.js e415c74c`) · working tree temiz (yalnızca 3 Türkçe doküman bilinçli untracked) · 9 commit lokal, push onayınla. **Benim tarafım bitmiştir — kalan her şey bu notta.**

> Bu dosya **sadece senin elle yapman gerekenleri** listeler. Güncel durum için: [BYOK_ROADMAP_TR.md](BYOK_ROADMAP_TR.md) · Teknik araştırma: [BYOK_FEASIBILITY_TR.md](BYOK_FEASIBILITY_TR.md) · Operatör dokümanı (commit'li): [docs/BYOK.md](BYOK.md)

## 🟢 KOD DURUMU (ben yaptım — 28 Kasım 15:00 itibarıyla)

**Faz 1 (BYOK) KODU TAMAM** — testleri geçiyor (480 test ✓, ruff ✓, eslint ✓, frontend build ✓):
- `agent/credentials.py` — Credential Router: anahtarlar AES-256-GCM ile şifreli SQLite'ta; OpenRouter / OpenAI / Gemini desteği
- `blueprints/credentials_bp.py` — `/api/credentials` (ekle/doğrula/sil, anahtar asla geri dönmüyor)
- `/api/agent/chat` — BYOK kullanıcının çağrıları kendi anahtarından; premium modeller ve günlük kota BYOK'ta otomatik açılır; memory (bellek) çağrıları da kullanıcı anahtarından
- UI: model menüsünde "AI Key" satırı + Connect modal'ı; akış ortasında anahtar hatası olursa "Open AI Key settings" butonu
- `tests/test_credentials.py` — 22 test (şifreleme, log sızıntısı, premium/kota bypass, endpoint'ler)

**Faz 4 (Dinamik MCP) ÇEKİRDEK TAMAM** (senin "yeni MCP'ler dinamik gelsin" istediğin):
- `MCP_SERVERS_JSON` env'i ile yeni MCP sunucusu = config kaydı (kod değişikliği YOK; `.env.example`'de format örneği var)
- `POST /api/admin/mcp/reload` → sunucular yeniden yüklenir, ajanın araç kataloğu canlı güncellenir (yeni araçlar eklenir, kaldırılan sunucunun araçları düşer)
- `GET /api/admin/mcp/status` → hangi sunucular bağlı, hangi araçlar yükli
- `tests/test_mcp_dynamic.py` — 10 test

**Spor dönüşünde seninle birlikte:** (1) senin gerçek OpenRouter test anahtarınla uçtan uca chat testi, (2) deploy, (3) hukuk metni taslağı onayı.

## 🧪 BERABER TEST PLANI (spor sonrası — senin OpenRouter anahtarınla, ~15 dk)

0. **Tek komutla tam zincir:**
   ```bash
   # terminal 1 — dev sunucu (loopback, auth bypass):
   SERVER_DEBUG=true SERVER_HOST=127.0.0.1 DEV_AUTH_BYPASS=true .venv/bin/python server.py
   # terminal 2 — smoke (anahtarını koy):
   OPENROUTER_TEST_KEY=sk-or-... .venv/bin/python scripts/byok_smoke.py
   ```
   → 10 adımlı checklist (anahtar bağlama, katalog filtresi, premium chat kendi anahtarınla, mid-stream hata UX'i, temizlik). Hepsi PASS ise Faz 1 canlıda tamamdır. ⚠️ Ben sahte anahtarla koştum: 9/10 PASS + sahte anahtar doğru şekilde reddedildi (invalid_key) — gerçek anahtarla 10/10 bekleniyor.
1. **UI'dan da bir kez:** `/app` → AI Key → Connect → chat akışını gözle (SSE token'lar, araç çağrıları, citation).
2. **Dinamik MCP:** Admin panel → MCP sekmesi → status → `MCP_SERVERS_JSON`'a sahte sunucu → Reload (+diff toast) → geri al → tekrar Reload.
3. **Eval regression:** Admin → Observability → eval run (sunucu anahtarında skorlar öncekiyle aynı).
4. Onayların sonrası: deploy (prod disk temizliği AGENTS.md'deki komutlarla) + push.

## ✅ Şimdi (5–15 dk each, hepsi senin hesaplarınla)

| # | İş | Nasıl | Ne kadar sürer | Bana lazım olan çıktı |
|---|---|---|---|---|
| 1 | **SIWC interest formu** | [openai.com/form/sign-in-with-chatgpt-interest](https://openai.com/form/sign-in-with-chatgpt-interest/) — Sightline'ı (bulutta barındırılan, ticari uygulama) ChatGPT plan usage programına başvur | 5–10 dk | Başvuru onay maili/ticket no; reddedilirse haber ver (Faz 2 iptal olur, sorun değil) |
| 2 | **OpenRouter hesabı hazırlığı** (kod tarafı için test anahtarı) | [openrouter.ai](https://openrouter.ai) → yeni bir **test amaçlı** API key oluştur (kendine ait; küçük kredi yükle, örn. $2) | 5 dk | Test anahtarını bana ver veya `.env`'e `TEST_OPENROUTER_KEY=` yaz (koda gömme) |
| 3 | **AdSense başvurusu** | [adsense.google.com](https://adsense.google.com) → site olarak Sightline domainini başvur; publisher ID (`ca-pub-...`) bekle | 10 dk + onay süresi | Publisher ID → `GOOGLE_ADSENSE_CLIENT` env'ine yazılınca `/ads.txt` otomatik açılır ([seo_bp.py:2023](../blueprints/seo_bp.py#L2023)) |

## 🔲 Onaylar / adımlar — GÜNCEL DURUM (28 Kasım akşam, kral dönüşü sonrası)

4. ✅ **Kota onayı UYGULANDI** (commit `d1a0ebe`): free **20/gün** · premium **100/gün** · misafir **3** — kod varsayılanı güncellendi, `.env`'den hâlâ override edilebilir.
5. ✅ **Hukuk onayı VERİLDİ** — [legal.html](../templates/legal.html)'deki "Your own AI key" + "Connected AI keys" bölümleri onaylı, deploy'la yayına girer. ⚠️ Faz 3 (chat içi banner) devreye girince Privacy'deki "Advertising is not loaded inside the signed-in application" cümlesi güncellenmeli + uygulama içi CMP gerekir.
6. ✅ **Premium hibe** — kral admin panel Users sekmesinden kendisi atayacak (rol butonları zaten var), kod tarafında iş yok.
7. ✅ **SIWC formu DOLDURULDU** — OpenAI onayı beklemede (Faz 2 flag'li bekliyor; onay gelirse haber ver).
8. ⏳ **OpenRouter kredi:** test anahtarı alındı, smoke **9/10** gerçek anahtarla (zincir kanıtlandı; tek eksi kredili tamamlama) — hesaba $5-10 kredi yüklenince tekrar koşulacak → 10/10. Testler bitince anahtar **silinip yenilenecek** (sohbete yapıştırıldı).
9. ✅ **AdSense — her şey hazır (28 Kasım akşam):** Publisher ID `ca-pub-7524889971875280` + Slot ID `8417935625` (mevcut "Sightline Crisis Banner" birimi) elimizde; doğrulama snippet'i server-side render ediliyor (commit `092f718`), ads.txt canlı, lokal testlerde hem "yalnız-doğrulama" hem "tam reklam" durumları kanıtlandı. ⏳ Tek bekleyen: AdSense → **Privacy & messaging → GDPR consent message** açılırsa `CMP_READY=true` dürüstçe set edilip deploy'la beraber tam servis açılır; açılmazsa deploy client-only gider (doğrulama yine çalışır, slot'lar consent gelene kadar kapalı).
10. ⏳ **Deploy + push:** 10/10 smoke sonrası kral onayıyla (prod'da `CREDENTIAL_MASTER_KEY` set edilerek).

## 🧪 Sonra birlikte (finalize)

7. Benim Faz 1 kodunu birlikte **test** ederiz: senin OpenRouter test anahtarıyla uçtan uca chat, anahtar ekle/sil UI, 401/402 hata ekranları, eval regression.
8. SIWC onayı gelirse → Faz 2'yi beraber açarız. Gelmezse → BYOK + hibe premium ile yola devam.

---
*Not: Bu üçlü (form/başvuru/onay) OpenAI + Google'nin tarafında bekliyor olacak; kod tarafı onlardan bağımsız ilerliyor, kimse kimseyi bloklamıyor.*
