# Naturwell Outreach Agent — Production Operator Runbook

Bu kılavuz, `https://outreach.naturwellhealthcare.com` canlı ortamı üzerinde günlük güvenli B2B keşif, taslak oluşturma, insan onayı ve kontrollü gönderim operasyonlarını adım adım standartlaştırır.

> **Önemli RBAC Kuralı:** `TEST_MODE=false` ortamında tüm korumalı uçlar geçerli `Authorization: Bearer <API_KEY>` (veya `X-API-Key`) başlığı gerektirir. Başlıksız veya imzasız `Bearer` istekleri `401`, yetkisiz rol istekleri `403` döner.

## Ortam Değişkenleri Hazırlığı

Komutları çalıştırmadan önce yerel kabukta aşağıdaki değişkenleri tanımlayın:

```bash
export BASE_URL="https://outreach.naturwellhealthcare.com"
export API_KEY_ADMIN="<NATURWELL_ADMIN_API_KEY / API_KEY_ADMIN>"
export API_KEY_OPERATOR="<NATURWELL_OPERATOR_API_KEY / API_KEY_OPERATOR>"
export API_KEY_REVIEWER="<NATURWELL_REVIEWER_API_KEY / API_KEY_REVIEWER>"
export API_KEY_VIEWER="<NATURWELL_VIEWER_API_KEY / API_KEY_VIEWER>"
export AI_PROVIDER="openai"   # Claude kullanılıyorsa: "anthropic"
export SEARCH_PROVIDER="serper"
```

---

## Bölüm 0 — Ön Koşul & Sağlık Kontrolü

Her operasyon oturumundan önce sistem sağlığı, güvenlik invariants ve dış sağlayıcı durumu doğrulanır:

```bash
# 1. Veritabanı hazırlık ve şema bütünlüğü (beklenen: status="ready", integrity="ok", table_count=22)
curl -sf "${BASE_URL}/health/readiness" | python3 -m json.tool

# 2. Güvenlik ayarları doğrulaması (AUDIT_READ; beklenen: test_mode=false, require_human_approval=true)
curl -sf -H "Authorization: Bearer ${API_KEY_VIEWER}" \
  "${BASE_URL}/health/config" | python3 -m json.tool

# 3. Kayıtlı sağlayıcı listesini gör (SYSTEM_ADMIN)
curl -sf -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  "${BASE_URL}/ops/providers" | python3 -m json.tool

# 4. Canlı Search & AI sağlayıcı probe kontrolleri (SYSTEM_ADMIN -> status="ok" beklenir)
curl -sf -X POST "${BASE_URL}/ops/providers/${SEARCH_PROVIDER}/probe" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  -H "Content-Type: application/json" \
  -d '{"category":"search"}' | python3 -m json.tool

curl -sf -X POST "${BASE_URL}/ops/providers/${AI_PROVIDER}/probe" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  -H "Content-Type: application/json" \
  -d '{"category":"ai"}' | python3 -m json.tool

# 5. SMTP bağlantı doğrulaması (SYSTEM_ADMIN)
curl -sf -X POST "${BASE_URL}/smtp/verify" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" | python3 -m json.tool
```

### Durdurma Kriterleri (No-Go Criteria)
Aşağıdakilerden **herhangi biri** görülürse **operasyonu derhal durdurun**:
- `GET /health/readiness` yanıtında `integrity != "ok"` veya `table_count != 22`
- `GET /health/config` yanıtında `test_mode != false` veya `require_human_approval != true`
- Probe yanıtında `status` değeri `"unhealthy"` veya `"error"` (örn. `API_KEY_MISSING`, `PROBE_FAILED`)
- `POST /smtp/verify` başarısız veya `5xx` dönüyorsa

---

## Bölüm 1 — Gerçek Arama ve AI Pilot Doğrulaması (`SYSTEM_ADMIN`)

Canlı keşif ve taslak üretimi öncesi gerçek sağlayıcıların `mock` fallback olmadan çalıştığı teyit edilir:

```bash
# 1. Gerçek Search Pilot çağrısı (adapter_type != "mock" ve HTTP 200 olmalı; eksik anahtarda 400 PROVIDER_NOT_CONFIGURED döner)
curl -sf -X POST "${BASE_URL}/ops/search/pilot/real" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  -H "Content-Type: application/json" \
  -d '{"query":"international patient coordination Germany clinic","market":"DE","limit":3}' \
  | python3 -m json.tool

# 2. Gerçek AI Pilot çağrısı (mevcut bir DRAFT_ID ile; yanıt/logda API anahtarı veya PII sızıntısı olmamalı)
export DRAFT_ID="<MEVCUT_DRAFT_ID>"
curl -sf -X POST "${BASE_URL}/ops/ai/pilot/real" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  -H "Content-Type: application/json" \
  -d "{\"draft_id\":\"${DRAFT_ID}\",\"preferred_language\":\"en\"}" \
  | python3 -m json.tool
```

---

## Bölüm 2 — Keşif ve Aday Kalifikasyonu (`DISCOVERY_RUN` → `CANDIDATE_REVIEW` → `LEAD_MANAGE`)

```bash
# 1. Canlı web keşfini başlat (DISCOVERY_RUN: operator/admin)
curl -sf -X POST "${BASE_URL}/discovery/run" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d '{
    "adapter_type": "live",
    "search_provider": "serper",
    "query": "Patientenvermittlung Deutschland Klinik",
    "market": "DE",
    "limit": 5,
    "search_depth": 1,
    "fetch_impressum": true,
    "auto_qualify": true
  }' | python3 -m json.tool

# 2. Bekleyen adayları listele (CANDIDATE_REVIEW: operator/reviewer/admin)
curl -sf -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  "${BASE_URL}/discovery/candidates?status=pending&limit=20" | python3 -m json.tool

# 3. Uygun adayı kalifiye et veya uygunsuzu reddet (CANDIDATE_REVIEW)
export CANDIDATE_ID="<CANDIDATE_ID>"
curl -sf -X POST "${BASE_URL}/discovery/candidates/${CANDIDATE_ID}/qualify" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" | python3 -m json.tool

# Alternatif ret komutu:
# curl -sf -X POST "${BASE_URL}/discovery/candidates/${CANDIDATE_ID}/reject" \
#   -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
#   -H "Content-Type: application/json" \
#   -d '{"reason":"Not a B2B healthcare facilitator"}'

# 4. Kalifiye adayı Lead olarak terfi ettir (LEAD_MANAGE: operator/admin)
curl -sf -X POST "${BASE_URL}/discovery/candidates/${CANDIDATE_ID}/promote" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d '{"actor":"operator"}' | python3 -m json.tool

# 5. İletişim istemeyen veya uygunsuz e-postayı suppression listesine ekle (LEAD_MANAGE)
curl -sf -X POST "${BASE_URL}/suppressions" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d '{"email":"optout@example.de","reason":"opt_out"}' | python3 -m json.tool
```

---

## Bölüm 3 — Kampanya ve Dry-Run Orkestrasyonu (`CAMPAIGN_MANAGE`)

Kampanyayı her zaman güvenli varsayılanlarla (`draft`, `execution_enabled=false`, `send_kill_switch=true`) oluşturun ve küçük pilot batch (`lead_ids` / `max_items`) ile ilerleyin. (Yönetişim motoru ayrıca 10/dk kampanya, 100/dk global ve 24 saat alıcı bazlı gönderim sınırı uygular.)

```bash
export LEAD_ID="<PROMOTED_LEAD_ID>"

# 1. Güvenli draft kampanya oluştur (CAMPAIGN_MANAGE)
curl -sf -X POST "${BASE_URL}/outreach/campaigns" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d "{
    \"name\": \"Pilot B2B Clinic Outreach DE\",
    \"description\": \"Controlled initial B2B referral pilot\",
    \"market\": \"DE\",
    \"language\": \"de\",
    \"lead_ids\": [\"${LEAD_ID}\"],
    \"execution_enabled\": false,
    \"send_kill_switch\": true
  }" | python3 -m json.tool

export CAMPAIGN_ID="<OLUSTURULAN_CAMPAIGN_ID>"

# 2. Dry-Run orkestrasyonu (ZORUNLU KURAL: campaign_id eksikse 400 CAMPAIGN_ID_REQUIRED döner)
curl -sf -X POST "${BASE_URL}/outreach/orchestrate/dry-run" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d "{
    \"campaign_id\": \"${CAMPAIGN_ID}\",
    \"lead_ids\": [\"${LEAD_ID}\"],
    \"max_items\": 5
  }" | python3 -m json.tool

# 3. Gerçek taslak ve Review Queue kaydı üreten orkestrasyon
curl -sf -X POST "${BASE_URL}/outreach/orchestrate" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d "{
    \"campaign_id\": \"${CAMPAIGN_ID}\",
    \"lead_ids\": [\"${LEAD_ID}\"],
    \"generate_ai_drafts\": true,
    \"max_items\": 5
  }" | python3 -m json.tool
```

---

## Bölüm 4 — Review Queue İnsan Onayı (`DRAFT_APPROVE`)

Onay işlemi Control Center UI (`https://outreach.naturwellhealthcare.com/control-center` → **Review Queue** sekmesi) veya aşağıdaki API akışıyla yalnızca `reviewer` / `admin` rolü tarafından yapılır (`operator` denemesi `403 Forbidden` döner):

```bash
# 1. Bekleyen Review Queue öğelerini listele (AUDIT_READ)
curl -sf -H "Authorization: Bearer ${API_KEY_REVIEWER}" \
  "${BASE_URL}/outreach/review-queue?status=pending_review&campaign_id=${CAMPAIGN_ID}" \
  | python3 -m json.tool

export ITEM_ID="<REVIEW_QUEUE_ITEM_ID>"
export DRAFT_ID="<DRAFT_ID>"

# 2. Taslak içeriğini, kanıt bağını ve doğrulama sonucunu incele
curl -sf -H "Authorization: Bearer ${API_KEY_REVIEWER}" \
  "${BASE_URL}/outreach/drafts/${DRAFT_ID}" | python3 -m json.tool

# 3. Gerekirse konu/gövde düzenlemesi yap (DRAFT_EDIT)
curl -sf -X PATCH "${BASE_URL}/outreach/drafts/${DRAFT_ID}" \
  -H "Authorization: Bearer ${API_KEY_REVIEWER}" \
  -H "Content-Type: application/json" \
  -d '{
    "subject": "B2B Klinische Überweisungs-Kooperation — Naturwell Healthcare",
    "body_text": "<DUZENLENMIS_METIN>",
    "change_summary": "KVKK/GDPR compliance and brand tone adjustment"
  }' | python3 -m json.tool

# 4. KVKK/GDPR & marka tonu kontrolü sonrası Review Queue öğesini onayla (DRAFT_APPROVE)
curl -sf -X POST "${BASE_URL}/outreach/review-queue/${ITEM_ID}/approve" \
  -H "Authorization: Bearer ${API_KEY_REVIEWER}" \
  -H "Content-Type: application/json" \
  -d '{"reason":"KVKK/GDPR, evidence grounding and brand tone verified"}' | python3 -m json.tool
```

### KVKK/GDPR ve Marka Tonu Kontrol Listesi
- Taslakta aldatıcı iddia, uydurma istatistik veya kaynak dışı vaat yok (`validation_status == "passed"`).
- Kişi adı web sitesinde doğrulanmadıysa ekip hitabı kullanılmış.
- Alıcı suppression listesinde değil ve ilk temas B2B kurumsal kapsamla sınırlı.

---

## Bölüm 5 — Simülasyon ve Kontrollü İlk Gönderim (`SIMULATE_SEND` → `SYSTEM_ADMIN`)

Canlı gönderim öncesi mutlaka simülasyon ve dahili SMTP testi çalıştırılır; canlı execution kapıları yalnızca `SYSTEM_ADMIN` tarafından açılır:

```bash
# 1. Onaylı taslak için SMTP'siz gönderim simülasyonu (SIMULATE_SEND: reviewer/admin)
curl -sf -X POST "${BASE_URL}/outreach/drafts/${DRAFT_ID}/simulate-send" \
  -H "Authorization: Bearer ${API_KEY_REVIEWER}" | python3 -m json.tool

# 2. Dahili test adresine SMTP smoke testi (SYSTEM_ADMIN; TEST_RECIPIENT yapılandırılmış olmalı)
curl -sf -X POST "${BASE_URL}/smtp/send-internal-test" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" | python3 -m json.tool

# 3. Kampanya durumunu draft -> review -> approved -> running aşamalarından geçir
curl -sf -X POST "${BASE_URL}/outreach/campaigns/${CAMPAIGN_ID}/status" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d '{"status":"review","reason":"Submitted for compliance approval"}' | python3 -m json.tool

curl -sf -X POST "${BASE_URL}/outreach/campaigns/${CAMPAIGN_ID}/status" \
  -H "Authorization: Bearer ${API_KEY_REVIEWER}" \
  -H "Content-Type: application/json" \
  -d '{"status":"approved","reason":"All pilot drafts approved"}' | python3 -m json.tool

# running durumuna geçiş SYSTEM_ADMIN gerektirir
curl -sf -X POST "${BASE_URL}/outreach/campaigns/${CAMPAIGN_ID}/status" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  -H "Content-Type: application/json" \
  -d '{"status":"running","reason":"Controlled first live send window"}' | python3 -m json.tool

# 4. Kampanya kill-switch kilidini aç (SYSTEM_ADMIN; global .env üzerinde de
# OUTREACH_EXECUTION_ENABLED=true ve OUTREACH_SEND_KILL_SWITCH=false tanımlı olmalıdır)
curl -sf -X PATCH "${BASE_URL}/outreach/campaigns/${CAMPAIGN_ID}" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  -H "Content-Type: application/json" \
  -d '{"execution_enabled":true,"send_kill_switch":false}' | python3 -m json.tool

# 5. Kontrollü gönderim intent'i yürüt (idempotency_key ile çift gönderim engellenir)
export IDEMPOTENCY_KEY="$(python3 -c 'import uuid; print(uuid.uuid4())')"
curl -sf -X POST "${BASE_URL}/outreach/execution/execute" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  -H "Content-Type: application/json" \
  -d "{\"draft_id\":\"${DRAFT_ID}\",\"idempotency_key\":\"${IDEMPOTENCY_KEY}\"}" \
  | python3 -m json.tool
```

---

## Bölüm 6 — İzleme, Yedek Geri Yükleme ve Acil Durdurma (Kill-Switch)

### Abonelikten Çıkma (Opt-Out)
- Her canlı e-posta, dilinde bir abonelikten çıkma altbilgisi ve `List-Unsubscribe` başlığı taşır.
- `PUBLIC_BASE_URL` ve `UNSUBSCRIBE_SECRET` ayarlıysa alıcı bağlantıya tıklayıp onayladığında (`POST /unsubscribe`) adresi otomatik olarak suppression listesine eklenir; kayıt `unsubscribe_link` nedeniyle denetim günlüğüne düşer.
- Sistem gelen kutusunu okumaz. "Abmelden / unsubscribe" yanıtlarını ve `mailto:` çıkış taleplerini her gün kontrol edip elle ekleyin:

```bash
curl -sf -X POST "${BASE_URL}/suppressions" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d '{"email":"kontakt@example.de","reason":"opt_out_reply"}' | python3 -m json.tool
```
- `UNSUBSCRIBE_SECRET` değiştirilirse daha önce gönderilmiş bağlantılar geçersiz olur.

### Günlük İzleme
```bash
# Gönderim kayıtlarını incele (AUDIT_READ)
curl -sf -H "Authorization: Bearer ${API_KEY_VIEWER}" \
  "${BASE_URL}/send-logs?limit=50&offset=0" | python3 -m json.tool

# Denetim izini (audit trail) incele (AUDIT_READ)
curl -sf -H "Authorization: Bearer ${API_KEY_VIEWER}" \
  "${BASE_URL}/audit-logs?limit=50&offset=0" | python3 -m json.tool
```

### Acil Durdurma (Kill-Switch Prosedürü)
Herhangi bir SMTP hatası, beklenmedik yanıt veya uyumluluk anomalisinde şu sırayla tüm gönderimleri durdurun:

```bash
# 1. İlgili kampanyayı anında paused durumuna çek ve kampanya kill-switch'ini aktifleştir
curl -sf -X POST "${BASE_URL}/outreach/campaigns/${CAMPAIGN_ID}/status" \
  -H "Authorization: Bearer ${API_KEY_OPERATOR}" \
  -H "Content-Type: application/json" \
  -d '{"status":"paused","reason":"Emergency operator halt"}' | python3 -m json.tool

curl -sf -X PATCH "${BASE_URL}/outreach/campaigns/${CAMPAIGN_ID}" \
  -H "Authorization: Bearer ${API_KEY_ADMIN}" \
  -H "Content-Type: application/json" \
  -d '{"execution_enabled":false,"send_kill_switch":true}' | python3 -m json.tool
```

Global gönderim kilidini tamamen kapatmak için sunucuda `/opt/naturwell-outreach-agent/.env` içinde `OUTREACH_SEND_KILL_SWITCH=true` ve `OUTREACH_EXECUTION_ENABLED=false` yapıp servisi yeniden başlatın:

```bash
sudo sed -i 's/^OUTREACH_EXECUTION_ENABLED=.*/OUTREACH_EXECUTION_ENABLED=false/' /opt/naturwell-outreach-agent/.env
sudo sed -i 's/^OUTREACH_SEND_KILL_SWITCH=.*/OUTREACH_SEND_KILL_SWITCH=true/' /opt/naturwell-outreach-agent/.env
sudo systemctl restart naturwell-outreach.service
```

### SQLite Yedek Geri Yükleme Prosedürü
Saatlik otomatik yedekler `/var/backups/naturwell-outreach/naturwell_outreach_<UTC_TIMESTAMP>.db.gz` altında saklanır:

```bash
# 1. Servisi ve yedek zamanlayıcısını durdur
sudo systemctl stop naturwell-outreach.service naturwell-outreach-backup.timer

# 2. Geri yüklenecek yedeği geçici dizine aç ve bütünlüğünü doğrula
export RESTORE_GZ="/var/backups/naturwell-outreach/naturwell_outreach_<UTC_TIMESTAMP>.db.gz"
gzip -dc "${RESTORE_GZ}" > /tmp/restore_check.db
sqlite3 /tmp/restore_check.db "PRAGMA integrity_check;"  # "ok" olmalı

# 3. Mevcut DB'nin güvenlik kopyasını al, yedeği yerleştir ve izinleri onar
sudo cp /var/lib/naturwell-outreach/naturwell_outreach.db /var/lib/naturwell-outreach/naturwell_outreach.db.pre_restore
sudo mv /tmp/restore_check.db /var/lib/naturwell-outreach/naturwell_outreach.db
sudo chown naturwell:naturwell /var/lib/naturwell-outreach/naturwell_outreach.db
sudo chmod 640 /var/lib/naturwell-outreach/naturwell_outreach.db

# 4. Servisi ve zamanlayıcıyı başlatıp hazırlık kontrolü yap
sudo systemctl start naturwell-outreach.service naturwell-outreach-backup.timer
curl -sf "https://outreach.naturwellhealthcare.com/health/readiness" | python3 -m json.tool
```
