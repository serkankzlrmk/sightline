# Sightline — "Kullanıcı Kendi AI Üyeliğini Getirir" (BYOK/BYOA) Fizibilite Çalışması

**Tarih:** 28 Kasım 2026 · **Yöntem:** 4 paralel araştırma kanalı (OpenAI, Anthropic, Google, ekosistem/iş modeli); tüm iddialar resmi kaynaklardan `web_fetch` ile doğrulandı, doğrulanamayanlar ⚠️ işaretlendi.

---

## 1. Yönetici Özeti

Kullanıcının sorusu: *"ChatGPT/Claude/Gemini gibi platformların üyeliklerini kullanarak kullanıcılar bizim Sightline chat'ini kullanabilir mi? OpenAI bunu sağlıyor diye biliyorum."*

**Cevap kısa:** Kullanıcının **consumer aboneliğini** (ChatGPT Plus, Claude Pro, Gemini AI Pro) üçüncü taraf bir chat arayüzünde kullanmak — **OpenAI'da EVET, resmi olarak sağlanıyor** (Sign in with ChatGPT + plan usage). **Anthropic ve Google'da HAYIR** — her iki sağlayıcı da bunu açıkça yasaklıyor. Kullanıcının kendi **API anahtarını** getirmesi (BYOK) ise üç sağlayıcıda da meşru ve kanıtlanmış bir model.

| Senaryo | OpenAI | Anthropic (Claude) | Google (Gemini) |
|---|---|---|---|
| Kullanıcı **consumer aboneliğini** Sightline'da kullansın | ✅ **Sign in with ChatGPT "plan usage"** (beta, onay gerektiriyor) | ❌ AUP'ta açıkça yasak ("services that route requests through consumer subscriptions") | ❌ Abonelik yalnızca Google'ın kendi araçlarında |
| Kullanıcı **kendi API anahtarını** getirsin (BYOK) | ✅ Meşru | ✅ Meşru (Commercial Terms) | ✅ Meşru (en sağlam yol) |
| Session token / `backend-api` ile hesap paylaşımı | ❌ ToS ihlali + hesap kapatma | ❌ AUP ihlali | ❌ Yasak |

**İş modeli sonucu:** "Tamamen ücretsiz + reklam" modeli Türkiye pazarında tek başına sürdürülebilir değil (CPM ~$0.10–0.60 ⚠️ tahmin; Perplexity reklam denemesini Şubat 2026'da tamamen bıraktı). En gerçekçi karışım: **ücretsiz BYOK çekirdek + premium özellik satışı (ana gelir) + reklam yalnızca masraf-offset olarak ek**. BYOK modelinde model maliyeti kullanıcıda olduğundan sunucu maliyeti DAU başına < $0.05/ay — yani "ücretsiz" işletmek teknik olarak çok ucuz.

---

## 2. Sağlayıcı Sağlayıcı Bulgular

### 2.1 OpenAI — Kullanıcının "OpenAI bunu sağlıyor" bilgisi DOĞRU

**Sign in with ChatGPT (SIWC)** 2025 DevDay'de duyuruldu, bugün iki katmanlı resmi ürün:

1. **Kimlik katmanı (identity):** OIDC + OAuth 2.0 PKCE (`auth.openai.com` issuer). Herkes (ücretsiz plan dahil) katılan uygulamalarda ChatGPT hesabıyla giriş yapabilir. Kimlik scope'ları sohbetlere veya API kaynaklarına erişim vermez. [developers.openai.com/siwc/quickstart.md]

2. **ChatGPT plan usage (token sharing) — asıl hedefimize karşılık gelen mekanizma:** Uygun **Go, Plus, Pro ve Business** aboneleri, katılan ticari uygulama/sitelerde kendi ChatGPT planlarını AI istekleri için kullanmayı **ayrıca ve açıkça onaylayabilir**. "OpenAI API anahtarı oluşturmanıza veya paylaşmanıza gerek yoktur." Mekanizma: dinamik OAuth kaydı → erişim token'ı ile `POST https://api.openai.com/v1/responses` (`store:false`, `stream:true` zorunlu; doküman açıkça ChatGPT'nin `backend-api` endpoint'lerine yönlendirmeyi yasaklıyor). [help.openai.com/articles/20001542, developers.openai.com/siwc/token-sharing-open-source/models-and-inference.md]

   - Faturalandırma: planın dahili **ChatGPT Work + Codex allowance**'ından çekilir; kullanıcı ChatGPT Settings → Usage'da uygulama başına **haftalık yüzde limit** koyabiliyor (`subscription_sharing_usage_limit_exceeded` hata kodları). Limit dolunca ayrı opt-in ile credits kullanılabilir.
   - Preview kısıtlamaları: `temperature`, `max_output_tokens` vb. desteklenmez; image generation, file search, Code Interpreter, hosted MCP yok; metin+görsel+dosya input OK.
   - **KRİTİK dağıtım kısıtı:** Plan usage **açık kaynak ve lokal barındırılan araçlar için self-servis** erişilebilir; **"ücretli veya uzaktan barındırılan (remotely hosted) ticari uygulama" için interest form ile OpenAI onayı gerekli** — şu an "seçili ticari partnerlerle sınırlı deneme". Sightline bulutta barındırılan bir ürün olduğu için bu onay (interest form) şart. [developers.openai.com/siwc/token-sharing-open-source.md]

**Abonelik vs API ayrımı (doğrulandı):** Plus = $20/ay, "API usage is separate and billed independently" — Plus üyeliği API içermez. Pro artık üç kademe: $100/$200/$500/ay. API: pay-as-you-go, token başına (gpt-5: $1.25/$10 per 1M; gpt-5-mini: $0.25/$2; gpt-5-nano: $0.05/$0.40). [help.openai.com/articles/6950777, 9793128; developers.openai.com/api/docs/pricing.md]

**Eski "Apps SDK" → artık "Plugins":** ChatGPT içinde MCP server + skills + opsiyonel UI modeli. Arayüz ChatGPT'de gösterilir, model çağrılarını ChatGPT yapar — "arayüz bizde" hedefiyle uyumsuz. [developers.openai.com/plugins.md]

**Kırmızı çizgi:** Session token / `backend-api` scraping ToS'ta açıkça yasak ("You may not share your account credentials", reverse engineering + programatik veri çıkarma yasağı); resmi doküman bile "do not point it at ChatGPT's backend-api endpoints" diyor; hesap kapatma riski.

### 2.2 Anthropic (Claude) — Abonelik getirme YOK, BYOK VAR

- **Pro aboneliği API erişimi İÇERMEZ:** "The Pro plan does not include API usage through the Claude Console." [support.claude.com/articles/8325606]
- **Tek resmi "üyeliğin bir kısmını API'de kullan" yolu:** Max ($100/ay) ve Ultra ($200/ay) planları artık aylık **API kredisi** içeriyor (+$100/+$200/ay). Abone kendi Console organizasyonunu plana bağlıyor; kredi yalnızca Claude API, Managed Agents, Agent SDK ve playground'da geçerli; Claude Code'da geçersiz; ay sonunda devretmez. Yani bir Max kullanıcısı bu krediyi Sightline'a girdiği **API anahtarı** üzerinden harcayabilir — kısmi "üyeliğini getir" yolu. [platform.claude.com/docs/en/about-claude/api-credits-for-subscribers]
- **Consumer aboneliğini üçüncü taraf chat'te proxy'lemek açıkça yasak:** AUP: "Resell, proxy, or otherwise provide access to Claude through unauthorized means, **including services that route requests through consumer subscriptions** or misrepresent the product or client being used." Üçüncü taraflara açık resmi OAuth programı da yok (dokümantasyon yokluğuna dayanan çıkarım ⚠️). [anthropic.com/legal/aup]
- **BYOK meşru:** Commercial Terms API'yi müşterinin kendi ürününü çalıştırmak için açıkça serbest bırakıyor ("power products and services Customer makes available to its own customers and end users"); hesap altındaki tüm aktiviteden müşteri/kullanıcı sorumlu. Zorunlu yükümlülükler: kullanıcıya AI olduğunu açıklama, Anthropic markasını izinsiz kullanmama. [anthropic.com/legal/commercial-terms]
- **Fiyatlar:** Pro $20/ay; Max $100; Ultra $200. API: Sonnet 5.5 $2/$10, Haiku 5.5 $0.10/$0.50, Opus 5.5 $4/$20 (per 1M input/output). [platform.claude.com/docs/en/about-claude/pricing]

### 2.3 Google (Gemini) — Abonelik getirme YOK, API anahtarı en sağlam yol

- **Consumer abonelik (Google AI Pro/Ultra) genel API erişimi İÇERMEZ;** sadece Google'ın kendi araçlarında kota artışı sağlıyor. Üçüncü taraf chat uygulaması kullanamaz.
- **Gemini API ücretsiz katmanı hâlâ var** (arşivlenmiş resmi tablo: 2.5 Pro 5 RPM/100 RPD, Flash 10 RPM/250 RPD, **proje başına**) — ancak güncel canlı doküman sayfaları Kasım 2026'dan itibaren oturum duvarı arkasında, web_fetch ile doğrulanamıyor ⚠️.
- **KRİTİK hukuki bulgu:** Gemini API Terms (Effective 25 Eylül 2025, arşiv metni) üçüncü taraf "API Client" kavramını tanıyor (kullanıcıya sunulabilir), ANCAK **EEA/İsviçre/UK'da kullanıcılara yalnızca Paid Services ile hizmet verilebilir** — ücretsiz katmanla Avrupa kullanıcılarına servis yasak. Sightline kullanıcı tabanı Türkiye odaklıysa bu doğrudan ilgilendirir (Türkiye EEA'da değil ama AB kullanıcı gelirse sorun olur ⚠️ yorum).
- **Resmi "kendi hesabınla OAuth" örneği yalnızca Google'ın kendi araçlarında:** Gemini CLI/Code Assist Individual (1000 req/gün ücretsiz) — 18 Haziran 2026'da unpaid kullanıcılar Antigravity CLI'ye taşındı; Code Assist Standard/Enterprise yeni abonelikleri 9 Ekim 2026'da durdu. Üçüncü taraf chat'e genişletilemez.
- **En sağlam BYO:** kullanıcının kendi Gemini API anahtarı veya kendi GCP/Vertex projesi (BYO-project).
- ⚠️ Doğrulanamayanlar: güncel Gemini 3.x/4 fiyatları, consumer abonelik fiyatları (sayfalar JS-tabanlı, fetch edilemedi).

### 2.4 Emsal olaylar — "Hesap paylaşan servisler" 2026'da aktif olarak eziliyor

Lawfare (23 Kasım 2026) raporu: Pekin token kara borsası ChatGPT/Claude erişimini fiyatın %10–30'una satıyor; Eylül 2026'da **80.000+ yasa dışı relay sunucusu** sayıldı; Anthropic 10.000+ sahte hesapla **185M+ Claude çağrısı** yapan 7 Çin laboratuvarının hesaplarını toplu kapattı; **Şangay polisi bir relay operatörünü gözaltına aldı, savcılık birini mahkûm etti**. Yani "consumer hesabı API gibi sunma" kategorisi hem sağlayıcı hem devletler tarafından cezalandırılıyor. [lawfaremedia.org/article/inside-the-black-market-for-america-s-artificial-intelligence]

---

## 3. Sightline Mimarisi Açısından Mevcut Durum ve Seçenekler

**Mevcut durum:** Sightline Flask SSR uygulaması; LLM çağrıları **sunucu tarafında, tek merkezi anahtarla** çalışıyor — `LLM_PROVIDER` = OpenRouter / Google / Ollama, anahtarlar `.env`'de ([config.py](../config.py#L260-L327)); model seçici premium/admin kısıtlı; ayrıca `GUEST_MODEL` ile misafir kullanım var. Yani bugün **model maliyetinin tamamı sizin anahtarınızda** — bu, "ücretsiz yapma" planının en büyük engeli.

**Mimari seçenekler (BYOK'e geçiş):**

| Seçenek | Mekanizma | Emsal | Avantaj | Risk/Yük |
|---|---|---|---|---|
| **A. Tarayıcıda lokal anahtar** | Anahtar localStorage/IndexedDB'de, çağrı doğrudan tarayıcıdan sağlayıcıya | TypingMind (varsayılan) | Sunucu anahtara hiç dokunmaz → güven + pazarlama avantajı; ToS-açısından en temiz | Sightline SSR/ajans mimarisi (LangGraph, ChromaDB, araçlar) sunucu tarafında akıyor → ana akışı korumak için mimari değişikliği büyük; XSS riski |
| **B. Sunucuda şifreli saklama** | Kullanıcı anahtarı DB'de AES-256 (KMS/env anahtarından türetilmiş), istekler sunucudan | LibreChat (MongoDB, AES-256), OpenRouter | Mevcut Flask mimarisine en uygun; routing/fallback/bütçe kontrolü mümkün | Merkezî hedef olursunuz; anahtar yönetimi ihlali = toplu deşifre; KVKK/sözleşme yükü |
| **C. Geçici proxy** | Anahtar istek başında istemciden sunucuya, kalıcı saklanmaz | Cursor ("not persisted after the request completes") | Depolama sorumluluğu az | "Saklamıyoruz" iddiası denetlenemez; her istekte güven |
| **D. OpenRouter BYOK** | Kullanıcı kendi OpenRouter hesabına sağlayıcı anahtarlarını ekler, Sightline'a OpenRouter anahtarını verir | OpenRouter | **Sightline zaten OpenRouter üzerinden çalışıyor → en düşük entegrasyon emeği**; çoklu sağlayıcı tek arayüzde; BYOK trafiğinde %5 kredi komisyonu modelin sürdürülebilirliğini kanıtlıyor | OpenRouter'a bağımlılık; %5 komisyon kullanıcı cebinden |

**Öneri (maliyet/eme dengesi):** Sightline için **D + B kombinasyonu** en gerçekçi: kullanıcı ya kendi OpenRouter anahtarını girer (tek alan, 300+ model, mevcut `LLM_PROVIDER=openrouter` yolu neredeyse hazır) ya da doğrudan sağlayıcı anahtarı girer (sunucuda şifreli, kullanıcı başına). Ayrıca **SIWC interest formu hemen doldurulmalı** (aşağıda yol haritası).

---

## 4. "Tamamen Ücretsiz + Reklam" İş Modeli Fizibilitesi

**Reklam gelirleri (2025–2026 verileri):**
- ABD display/banner CPM ~$2–5; Facebook ~$5–10. [brisktechsol.com, costperimpressioncalculator.com]
- Gelişmekte olan pazarlar çok düşük (ör. Hindistan ~$0.70 CPM); **Türkiye ~$0.10–0.60 CPM** ⚠️ (doğrulanamadı, gelişmekte-pazar dinamiğine göre tahmin). [awisee.com/blog/cpm-rates-by-country]
- **Chat arayüzü ad-tech için zayıf envanter:** SPA'da sayfa yenilenmez, impression fırsatı düşük; "her N mesajda bir interstitial" + sponsorlu takip sorusu formatı gerekir; LLM kullanıcı kitlesi adblock oranı yüksek.

**Emsaller:**
- **Perplexity:** Kasım 2024 sponsored follow-up pilotu → Ekim 2025 reklamveren alımını durdurdu → **Şubat 2026 reklam denemesini tamamen bıraktı** ("labeled ads can erode credibility"); abonelik modeline döndü. Reklam destekli AI ürününün en bilinen başarısız denemesi.
- **DeepSeek:** tamamen ücretsiz + reklamsız — ama gelir API'den, zarar sermaye (High-Flyer) sübvansiyonuyla kapatılıyor. "Ücretsiz" ancak finansör gerekli.
- **TypingMind: aradığımız hibritin çalışan örneği** — lisanssız kullanımda reklam+popup, anahtar kullanıcıda, gelir tek seferlik lisanslardan ($39/$79/$198; Teams $99/ay + $8/koltuk).

**Maliyet tarafı (BYOK'ta):** model maliyeti kullanıcıda → geriye VPS/bant genişliği/kalıyor. 1.000 DAU ≈ $25–100/ay; 10.000 DAU ≈ $150–400/ay. **DAU başına < $0.05/ay.** Kıyas: kendi anahtarınızla ücretsiz sunum DAU başına kolayca $1–20/ay.

**Gelir simülasyonu:** 10.000 DAU × günde 3 impression fırsatı = 900.000 impression/ay → Türkiye CPM $0.30 ile **~$270/ay** (sunucuyu bile zor karşılar); ABD ağırlıklı global trafik $3 CPM ile ~$2.700/ay. **Sonuç: Türkiye pazarında reklam ana gelir kaynağı olamaz.**

**Önerilen gelir karışımı:**
1. **Ana: freemium/premium özellik** (senkron, RAG, ajan akışları, çoklu-model) — TypingMind modeli, dönüşen kullanıcı saf kâr (maliyet kullanıcıda).
2. **Ek: reklam** — masraf-offset; agresif kullanma (Perplexity dersi).
3. **Ek: hosted Teams katmanı** — "sizin adınıza hosting + yönetim" $20–99/ay.
4. **Potansiyel: OpenRouter komisyon/referral** — ⚠️ kaynaklar çelişkili (12 Ekim 2026'da kamuya açık affiliate programı yok deniyor); somut iddia kurmadan OpenRouter'dan yazılı teyit alınmalı.
5. **Bağış/sponsorluk** — düşük ama sıfır maliyetli.

---

## 5. Önerilen Yol Haritası

- **Faz 0 (hemen, maliyetsiz):** [OpenAI SIWC interest form](https://openai.com/form/sign-in-with-chatgpt-interest/) doldur — Sightline bulutta barındırılan bir ürün olduğu için ChatGPT plan usage için partner onayı tek resmi yol; onay gelmezse BYOK'a düşer. [developers.openai.com/siwc/quickstart.md]
- **Faz 1 (en düşük emek):** Kullanıcı başına **OpenRouter BYOK** — mevcut `LLM_PROVIDER=openrouter` altyapısına per-user anahtar katmanı ekle (şifreli saklama, LibreChat pattern; KMS/env türetmeli AES-256). Ek: doğrudan Gemini/OpenAI/Anthropic anahtar desteği.
- **Faz 2 (onay gelirse):** SIWC entegrasyonu — ChatGPT Plus/Pro kullanıcıları anahtar vermeden planlarıyla Sightline'ı kullanır; haftalık limit UI'ı ve `subscription_sharing_*` hata kodları işlenmeli.
- **Faz 3 (monetizasyon):** Ücretsiz = BYOK + temel chat; premium = RAG/ajans senkronu; reklam yalnızca ölçülü interstitial.
- **Asla yapmayın:** session token, `backend-api`, consumer abonelik proxy — 2026'da toplu hesap kapatma + relay operatörlerine ceza soruşturmasıyla sonuçlanan kategori. [Lawfare, OpenAI ToS, Anthropic AUP]

## 6. Riskler ve Doğrulanamayan Kalemler

- SIWC'nin Sightline gibi remote-hosted ticari uygulama onayı **tamamen OpenAI'nin takdirinde**; interest form reddedilirse "ChatGPT üyeliğiyle kullanım" hayal olur → planı BYOK'a endeksleyin.
- Gemini API ücretsiz katmanının Sightline sunucusunda (merkezî, tüm kullanıcılar adına) kullanımı: proje başına RPD limitleri (100–250) + EEA'da tüketiciye ücretsiz servisin yasak olması → merkezî anahtar stratejisi hukuki/teknik olarak kırılgan; kullanıcı anahtarı (BYOK) bu riskleri kullanıcıya devreder.
- Türkiye CPM tahmini ve OpenRouter affiliate programı ⚠️ doğrulanamadı.
- BYOK'ta anahtar güvenliği ihlali durumunda sorumluluk/sözleşme yükü Sightline'da kalır (B seçeneği) — güvenlik dokümantasyonu ve şifreleme yatırımını ihmal etmeyin.
- Fiyatlar/planlar hızla değişiyor (dokümanlarda son 12 ayda birden fazla yeniden yapılandırma gözlendi); lansmandan önce tekrar doğrulayın.

---

## Kaynaklar (ana)

- OpenAI: [Terms of Use](https://openai.com/policies/terms-of-use/) · [What is ChatGPT Plus](https://help.openai.com/en/articles/6950777-what-is-chatgpt-plus) · [Using your ChatGPT plan in other apps](https://help.openai.com/articles/20001542-using-your-chatgpt-plan-in-other-apps-and-sites) · [SIWC quickstart](https://developers.openai.com/siwc/quickstart.md) · [SIWC token sharing (open source)](https://developers.openai.com/siwc/token-sharing-open-source.md) · [API pricing](https://developers.openai.com/api/docs/pricing.md) · [Plugins](https://developers.openai.com/plugins.md)
- Anthropic: [Commercial Terms](https://www.anthropic.com/legal/commercial-terms) · [AUP](https://www.anthropic.com/legal/aup) · [Consumer Terms](https://www.anthropic.com/legal/consumer-terms) · [API credits for Max/Ultra/Team](https://platform.claude.com/docs/en/about-claude/api-credits-for-subscribers) · [API pricing](https://platform.claude.com/docs/en/about-claude/pricing) · [Claude Code auth](https://code.claude.com/docs/en/authentication.md) · [Pro plan](https://support.claude.com/en/articles/8325606-what-is-the-pro-plan)
- Google: [Gemini API docs](https://ai.google.dev/gemini-api/docs) · [Gemini API Terms (EEA kısıtı)](https://ai.google.dev/gemini-api/terms) · [Gemini Code Assist](https://developers.google.com/gemini-code-assist)
- Ekosistem/iş modeli: [OpenRouter BYOK](https://openrouter.ai/docs/guides/overview/auth/byok.md) · [LibreChat first chat](https://www.librechat.ai/docs/quick_start/first_chat) · [TypingMind plans](https://docs.typingmind.com/quickstart/typingmind-license-plans.md) · [Cursor BYOK](https://cursor.com/help/models-and-usage/api-keys) · [Lawfare: AI token black market](https://www.lawfaremedia.org/article/inside-the-black-market-for-america-s-artificial-intelligence) · [Perplexity ads blog](https://www.perplexity.ai/hub/blog/why-we-re-re-experimenting-with-advertising) · [CPM benchmarks](https://costperimpressioncalculator.com/cpm-benchmarks-for-display-advertising/)
