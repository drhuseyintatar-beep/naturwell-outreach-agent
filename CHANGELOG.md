# Changelog

Bu sürüm notu, `naturwell-outreach-agent` (`agent/final-production-backup`) dalında gerçekleştirilen `B1`–`B9` denetim bulgularının ve `R1`–`R7` güvenlik/çalışabilirlik sertleştirmeleri ile Hostinger VPS `deploy/` üretim paketinin kapsamlı özetidir.

## [Unreleased / Claude AI Provider]

### Added
- **Claude bağlantısı:** `AI_PROVIDER=anthropic` artık Anthropic Messages API'yi kullanan `AnthropicAIProvider` ile çalışır (varsayılan model `claude-haiku-5-5`). Eksik, kesilmiş veya reddedilmiş yanıtlar taslağa dönüşmez; uydurma bilgi denetimi her zaman çalışır.
- **E-posta komutu v2 (yalnızca Claude):** Naturwell hakkında söylenebilecek bilgiler, en fazla 120 kelime, tek soru ve sabit imza. OpenAI ve mock v1 ile devam eder.

### Security
- `AI_PROVIDER=anthropic` iken `AI_API_URL` boşsa Claude anahtarı OpenAI adresine gönderiliyordu. Anahtar artık yalnızca `https://api.anthropic.com` adresine gider; OpenAI bağlantısı da `sk-ant-` ile başlayan anahtarları reddeder.

### Fixed
- `/ops/ai/pilot/real` kayıtları sabit `v1` yerine gerçekten kullanılan komut sürümünü yazar.

### Tests
- `tests/test_anthropic_provider.py`.

## [Unreleased / Rebinding, Double-Send and Opt-Out]

### Security
- **Ö2 — DNS rebinding:** `SafeHttpFetcher` artık `PinnedResolutionBackend` kullanan bir httpx transport ile bağlanır: adres bağlantı anında çözülür, tüm IP'ler `is_ip_allowed` ile doğrulanır ve doğrulanan IP'ye bağlanılır. TLS SNI/sertifika kontrolü orijinal alan adıyla yapılır. Ortam proxy'leri (`trust_env`) kapatıldı. httpx/httpcore iç yapısı değişirse transport kurulumu hata verir (fail-closed).
- **Ö6 — Eşzamanlı çift gönderim:** `claim_execution_intent_for_send` alıcı başına `BEGIN IMMEDIATE` altında `sending` durumunu atomik olarak alır; yalnızca kazanan istek SMTP'ye bağlanır, diğeri `SEND_ALREADY_IN_PROGRESS` ile engellenir. Canlı uygunluk `sending` intent'leri de önceki gönderim sayar.

### Added
- **Abonelikten çıkma:** Canlı e-postalara dil bazlı (DE/EN/TR) altbilgi ve `List-Unsubscribe` başlığı eklenir. `PUBLIC_BASE_URL` + `UNSUBSCRIBE_SECRET` ayarlıysa HMAC imzalı tek tık bağlantısı ve `List-Unsubscribe-Post` (RFC 8058); değilse `mailto:` ve "yanıtlayarak çıkın" metni. Kimlik doğrulamasız `GET /unsubscribe` (yalnızca onay sayfası) ve `POST /unsubscribe` (suppression ekler).
- `install_vps.sh` `UNSUBSCRIBE_SECRET` üretir.

### Tests
- `tests/test_rebinding_double_send_unsubscribe.py` (12 test).

## [Unreleased / Code Review Fixes]

### Fixed
- **K1 — Simülasyon canlı gönderimi kilitliyordu:** `simulate-send` sonrası `simulated` durumundaki onaylı taslaklar artık canlı gönderime uygun (`APPROVED_DRAFT_STATUSES`). Canlı uygunlukta `PRIOR_EXECUTION_EXISTS`, alıcı bekleme süresi ve hız limitleri yalnızca `executed` intent'leri sayar; kuru çalıştırmalar canlı gönderimi engellemez. Onaylanan sürüm ile mevcut sürüm farklıysa `APPROVAL_VERSION_MISMATCH`.
- **K2 — Halüsinasyon koruması fail-closed:** Yeni taslaklar `validation_status=pending` ile başlar; içerik değişikliği `pending`e döndürür ve `PATCH /outreach/drafts/{id}` doğrulamayı yeniden çalıştırır. `generate-drafts` ve orkestratör doğrulama sonucunu taslağa yazar. Onay; `failed`, `validation_failed` ve `error` durumlarının tümünü reddeder.
- **K3 — Onaylayan kimliği:** `approve`/`reject`/`PATCH`, aday ret/terfi, kampanya durumu ve suppression kayıtlarında kişi her zaman doğrulanmış kimlikten alınır; gövdedeki `actor` yok sayılır (discovery job `run` ucundaki worker kimliği hariç).
- **K4 — Kontrol paneli kimlik doğrulaması:** Panel başlığına API anahtarı/token girişi eklendi; anahtar `sessionStorage`'da tutulur ve tüm aynı-origin isteklere `Authorization: Bearer` olarak eklenir.

### Security
- **Ö1:** Eski `POST /drafts/{id}/send` ucu `410 Gone` döner; `OutboundMailer.send_draft` SMTP'ye hiç bağlanmaz (`LEGACY_SEND_RETIRED`).
- **Ö5:** `TEST_MODE=false` iken `/docs`, `/redoc`, `/openapi.json` kapalı; `/health/config` ve `/metrics/summary` `AUDIT_READ` ister.

### Deployment
- **Ö3:** `install_vps.sh` sertifika yoksa yalnızca ACME sunan `nginx-naturwell-outreach-bootstrap.conf` kurar; sertifika `certbot certonly --webroot` ile alınır, ardından tam yapılandırmaya geçilir.
- **Ö4:** `POST /smtp/verify` ve `POST /smtp/send-internal-test` (yalnızca gönderici alan adındaki dahili adrese) üretimde de çalışır; `.env.production.example`'a `TEST_RECIPIENT` eklendi.

### Tests
- `tests/test_review_fixes.py` (10 regresyon testi). Kimlik değişikliğinden etkilenen testler doğrulanmış aktör başlığıyla güncellendi.

## [Unreleased / Production Readiness Hardening]

### Security (Güvenlik Sertleştirmeleri)
- **B1 — Tüm Korumasız Uçlara RBAC Zorunluluğu (`c998d8c`):** Uygulamadaki 96 `APIRoute` envanteri üzerinden önceden yetkisiz açık olan 52 iş/operasyon ucuna `require_permission` bağımlılığı eklendi. Kill-switch / `execution_enabled` bayrakları, kampanya `running` geçişi, SMTP doğrulama/test, iş kurtarma ve suppression silme uçları `SYSTEM_ADMIN` kapısına bağlandı; `PUBLIC_ALLOWLIST` dışındaki her uç için kalıcı route-tarama testi eklendi.
- **B2 — Rate Limiter Sessiz No-Op Düzeltmesi (`e4ac638`):** `enforce_rate_limit()` doğrudan çağrıldığında `actor`/`key` olmadan kontrolsüz dependency fonksiyonu döndüren kusur ortadan kaldırıldı (eksik/hatalı argümanda `TypeError`), FastAPI dependency fabrikası `rate_limit_dependency()` olarak ayrıldı ve tüm pilot/probe uçlarında aktör anahtarı bağlandı.
- **B3 — `ProviderException.sanitized_message` ile Sır/PII İzolasyonu (`f2087d2`):** `ProviderException` için Bearer/Basic token, API anahtarı, URL userinfo/query parametresi ve e-posta PII verilerini maskeleyen `sanitized_message` ve `sanitize_provider_message` eklendi; API hata işleyicisi ile orkestratör hizalandı.
- **R2 — Sabit-Zamanlı Token Doğrulaması ve Örtük Admin Fallback Kaldırılması (`e0f8906`):** `naturwell/auth.py` içindeki imzasız `Bearer` substring eşleşmesi (`"admin" in token`) ve `TEST_MODE=true` iken başlıksız isteklere otomatik `admin` yetkisi veren fallback kaldırıldı. `hmac.compare_digest` ile sabit-zamanlı API anahtarı (`NATURWELL_*_API_KEY` / `API_KEY_*`) ve HMAC-SHA256 imzalı token (`NATURWELL_AUTH_SIGNING_SECRET` / `AUTH_SECRET_KEY`) doğrulaması eklendi; `Role.VIEWER` tanımlandı.
- **R3 — HTTP Redirect SSRF Koruması (`ad40735`):** `SafeHttpFetcher` (`naturwell/scraper.py`) içinde otomatik yönlendirme takibi kapatıldı (`follow_redirects=False`). Her `301`/`302`/`303`/`307`/`308` yönlendirmesinde `Location` hedefi `urljoin` ile çözülüp `validate_target_url` (şema, yasaklı host, DNS, özel/loopback/metadata IP/CIDR) kontrolünden geçirilir ve `max_redirects` (varsayılan `5`) ile sınırlandırılır.

### Fixed & Changed (Hata Düzeltmeleri ve Mimari İyileştirmeler)
- **B4 — Discovery Adaptörü ve Fail-Closed Canlı Arama Pilotu (`164215c`):** `get_discovery_adapter` çağrısı keyword argümanlarına düzeltildi; `RealSearchPilotResponse` şemasına `adapter_type` alanı eklendi ve `mock` dışı sağlayıcı eksik API anahtarıyla çağrıldığında sessiz fallback yerine `400 PROVIDER_NOT_CONFIGURED` döndürülmesi sağlandı.
- **B5 & B6 — Repository Outbound Şema Hizalaması ve Orkestratör Metodları (`77b180b`, `53a2c81`):** `save_orchestrated_lead` 22 tablolu gerçek outbound SQLite şemasına (`campaign_recipients`, `email_drafts.version`, `email_draft_versions`, `outreach_review_queue`) hizalandı. Eksik `get_campaign_recipient_by_email` eklendi, `get_email_draft_by_recipient` bağlandı ve geniş `except Exception` blokları dar istisna yakalama + yapılandırılmış loglamaya indirgendi.
- **B7 — Zorunlu `campaign_id` Doğrulaması (`1179ea2`):** `campaign_id` olmadan yapılan orkestrasyon çağrılarında taslakların sessizce atlanması engellenerek API ve orkestratör sınırında `400 CAMPAIGN_ID_REQUIRED` doğrulaması eklendi.
- **B8 & R4 — Control Center Review Queue UI ve `/health/config` Düzeltmesi (`5eb5ea3`, `293ac7f`):** `static/app.js`, `static/index.html` ve `src/control-center/api-client.ts` üzerine Review Queue sekmesi, onay/ret aksiyonları ve `403 Forbidden` hata gösterimi eklendi; `loadExecutionConfig()` çağrısı `/config` yerine `/health/config` ucuna düzeltilip `configuration` yükünü açacak şekilde güncellendi.
- **B9 — Pilot Ortak Şablonlarının Yapılandırmaya Taşınması (`b53778d`):** `naturwell/services.py` içindeki gömülü pilot firma dalları (`travelmed`, `inaya`, `pegasus`) `naturwell/config.py` (`PilotPartnerTemplate`, `PILOT_PARTNER_TEMPLATES_JSON`) altına taşındı.
- **R1 — Bağımlılık Sürüm Sabitlemesi (`8c7ccae`):** `requirements.txt` içinde `opentelemetry-api>=1.24,<1.46` ve `opentelemetry-sdk>=1.24,<1.46` sabitlenerek `fastapi` ASGI telemetry katmanındaki `TypeError` uyumsuzluğu çözüldü.
- **R5 — `EXTERNAL_PROVIDER_MODE` Canlı Execution Kapısı (`5ec0056`):** `ExecutionEligibilityEngine` içinde `EXTERNAL_PROVIDER_MODE=true` iken yalnızca `test_mode=False`, `outreach_execution_enabled=True` ve `outreach_send_kill_switch=False` koşullarının tamamı aktif olduğunda onaylı canlı gönderime izin verilir.
- **R6 — `ops_provider_probe` Sağlayıcı Sağlık Kontrolü Delegasyonu (`462a2b7`):** `POST /ops/providers/{provider}/probe` ucu `.probe()` yoksa sağlayıcının `.health()` metodunu çağırarak gerçek `unhealthy`/`error` durumlarını ve `last_error_code` değerini raporlar.
- **R7 — Test Veritabanı `tmp_path` İzolasyonu (`b3caab1`):** Taslak, kişi doğrulama ve kalifikasyon testleri `pytest` `tmp_path` fixture'ına izole edildi ve geçmiş `data/test_*.db` kalıntıları temizlendi.

### Breaking Changes (Kırıcı Değişiklikler)
- **Yetkisiz / İmzasız İstekler (`401 Unauthorized` — R2):** `TEST_MODE=false` altında tüm korumalı uçlar doğrulanmış API anahtarı veya HMAC imzalı `Bearer` token gerektirir; imzasız `Bearer` token'lar ve `TEST_MODE=true` altında açık test rolü başlığı taşımayan istekler `401` ile reddedilir.
- **Korumasız İş ve Operasyon Uçları (`403 Forbidden` — B1):** Önceden açık olan 52 endpoint artık rol tabanlı `require_permission` izni zorunlu kılar.
- **Orkestrasyonda `campaign_id` Zorunluluğu (`400 CAMPAIGN_ID_REQUIRED` — B7):** `POST /outreach/orchestrate` ve `/dry-run` uçlarına geçersiz/boş `campaign_id` ile gönderilen istekler sessizce atlanmak yerine `400` döner.
- **Canlı Arama Pilotu Fail-Closed Davranışı (`400 PROVIDER_NOT_CONFIGURED` — B4):** `POST /ops/search/pilot/real` üzerinde `mock` dışı bir sağlayıcı seçiliyse ve API anahtarı eksikse sessizce mock veriye dönülmez.

### Deployment & Infrastructure (`deploy/` Paketi)
- **Üretim Go-Live Otomasyonu (`d519f89`):** `deploy/.env.production.example` (env alias uyumluluğu ve `PILOT_PARTNER_TEMPLATES_JSON=[]` ile), SQLite yazma kilidi güvenliği için tek worker'lı `deploy/naturwell-outreach.service` (`--workers 1`) ve 8 adımlı çalıştırılabilir `deploy/deploy_smoke_test.sh` eklendi.
- **Nginx TLS Reverse Proxy & Saatlik SQLite Yedekleme (`13c582a`):** `deploy/nginx-naturwell-outreach.conf` (HTTPS TLSv1.2/1.3, HSTS, `nosniff`, `DENY`, `X-Robots-Tag: noindex, nofollow`, `/ops/` & `/` rate limit), `deploy/naturwell-outreach-backup.service` + `deploy/naturwell-outreach-backup.timer` (`sqlite3 .backup` + `PRAGMA integrity_check` + `gzip` + 7 gün rotasyon) ve `deploy/README.md` kurulum kılavuzu eklendi.

### Verification Metrics (Doğrulama Metrikleri)
- **Pytest:** `482 passed, 2 skipped, 0 failed` (yalnızca `RUN_LIVE_PROVIDER_TESTS` ile kapılı 2 canlı entegrasyon testi atlandı; `data/test_*.db` kalıntısı `0`).
- **Vitest:** `7 test dosyası, 59 passed, 0 failed`.
- **TypeScript:** `npm run check` (`tsc --noEmit`) exit code `0`.
