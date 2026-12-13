# Naturwell Outreach Agent — Hostinger VPS Deployment Guide


## Quick start (fresh Hostinger VPS, Ubuntu 22.04/24.04)
1. In hPanel, add an **A record** for `outreach.naturwellhealthcare.com` pointing to the VPS IP.
2. On the VPS as root:
```bash
curl -fsSL https://raw.githubusercontent.com/drhuseyintatar-beep/naturwell-outreach-agent/main/deploy/bootstrap_server.sh -o bootstrap_server.sh
sudo DOMAIN=outreach.naturwellhealthcare.com ADMIN_ALLOWED_IPS="<your static IP>" bash bootstrap_server.sh
```
`ADMIN_ALLOWED_IPS` (space or comma separated IPs/CIDRs) limits the Control Center and the API to those addresses; `/unsubscribe` and `/health` stay public so recipients can opt out. Without it the installer warns and leaves the site open to any IP (API keys are still required). To change the list later, re-run `sudo ADMIN_ALLOWED_IPS="..." ./deploy/install_vps.sh`; it is written to `/etc/nginx/snippets/naturwell-outreach-allowlist.conf`.

The `X-Actor-Role` style role headers only work in `TEST_MODE` for direct loopback requests outside production; anything through nginx needs an API key or signed token.
The script installs packages, enables the firewall, installs the app, obtains the Let's Encrypt certificate (certbot asks for an e-mail and terms consent) and switches nginx to HTTPS. If DNS is not ready it stops after step 4; re-run it once the record resolves.

Live sending stays off (`OUTREACH_EXECUTION_ENABLED=false`, `OUTREACH_SEND_KILL_SWITCH=true`) and AI/search providers start disabled until API keys are added to `/opt/naturwell-outreach-agent/.env`.

## Bounce mailbox (optional)
1. In hPanel create a separate mailbox, e.g. `bounces@naturwell.com.tr` (not an alias of `info@`).
2. Add `BOUNCE_EMAIL` and `BOUNCE_EMAIL_PASSWORD` to `/opt/naturwell-outreach-agent/.env`, then `sudo systemctl restart naturwell-outreach`.
3. Call `POST /smtp/verify` (admin key): `bounce_sender: "ok"` means the SMTP server accepts it as envelope sender. If it says `rejected`, remove `BOUNCE_EMAIL` again; live sends would otherwise fail with `BOUNCE_SENDER_REJECTED`.
4. `naturwell-outreach-bounces.timer` processes the mailbox every 15 minutes (`journalctl -u naturwell-outreach-bounces`). Only that mailbox is read; `info@` never is.

## Tek Komutla VPS Kurulumu (`sudo ./deploy/install_vps.sh`)

```bash
sudo ./deploy/install_vps.sh
```

`install_vps.sh` betiği şu adımları idempotent olarak yürütür:
- `naturwell` sistem kullanıcısını ve `/opt/naturwell-outreach-agent`, `/var/lib/naturwell-outreach`, `/var/backups/naturwell-outreach`, `/var/www/certbot` dizinlerini oluşturur.
- `.venv` sanal ortamını kurup `requirements.txt` bağımlılıklarını ve `pip check` bütünlüğünü doğrular.
- `/opt/naturwell-outreach-agent/.env` henüz yoksa şablondan kopyalayıp `AUTH_SECRET_KEY`, `API_KEY_ADMIN`, `API_KEY_OPERATOR`, `API_KEY_REVIEWER`, `API_KEY_VIEWER` anahtarlarını otomatik üretir (`chmod 600`); mevcut `.env` dosyasına dokunmaz.
- `systemd` servis + saatlik yedek timer birimlerini ve Nginx konfigürasyonunu kurar, ardından yerel `http://127.0.0.1:8000` üzerinden 8 adımlı `deploy_smoke_test.sh` doğrulamasını çalıştırır.

## Güvenlik Duvarı & Fail2Ban (`sudo ./deploy/setup_firewall_and_fail2ban.sh`)

```bash
sudo ./deploy/setup_firewall_and_fail2ban.sh
```

- UFW ile gelen tüm trafiği varsayılan olarak kapatır (`default deny incoming`), yalnızca `22/tcp` (OpenSSH), `80/tcp` ve `443/tcp` portlarına izin verir.
- `deploy/fail2ban-naturwell.conf` (`[naturwell-auth-abuse]`) yapısını `/etc/fail2ban/jail.d/naturwell-outreach.conf` konumuna kurar; Nginx üzerinde 300 sn içinde 10 adet `401`/`403` denemesi yapan IP'leri 3600 sn engeller.

---

## 1. Prerequisites & Directories (Manuel Kurulum Referansı)
```bash
sudo useradd --system --shell /usr/sbin/nologin --no-create-home naturwell || true
sudo mkdir -p /opt/naturwell-outreach-agent /var/lib/naturwell-outreach /var/backups/naturwell-outreach /var/www/certbot
sudo chown -R naturwell:naturwell /opt/naturwell-outreach-agent /var/lib/naturwell-outreach /var/backups/naturwell-outreach
```

Prepare `/opt/naturwell-outreach-agent/.env` from `deploy/.env.production.example` and generate cryptographic secrets:
```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
sudo chmod 600 /opt/naturwell-outreach-agent/.env
sudo chown naturwell:naturwell /opt/naturwell-outreach-agent/.env
```

## 2. TLS Certificate & Nginx Reverse Proxy
The full site config references the certificate files, so nginx cannot load it before the certificate exists. Start with the HTTP-only bootstrap site, issue the certificate with the webroot method, then switch to the full config:
```bash
sudo apt-get update && sudo apt-get install -y nginx certbot sqlite3
sudo cp deploy/nginx-naturwell-outreach-bootstrap.conf /etc/nginx/sites-available/naturwell-outreach
sudo ln -sf /etc/nginx/sites-available/naturwell-outreach /etc/nginx/sites-enabled/naturwell-outreach
sudo nginx -t && sudo systemctl reload nginx
sudo certbot certonly --webroot -w /var/www/certbot -d outreach.naturwellhealthcare.com
# The full config includes an operator IP allowlist snippet; it must exist (install_vps.sh writes it):
printf 'allow 203.0.113.10;\ndeny all;\n' | sudo tee /etc/nginx/snippets/naturwell-outreach-allowlist.conf
sudo cp deploy/nginx-naturwell-outreach.conf /etc/nginx/sites-available/naturwell-outreach
sudo nginx -t && sudo systemctl reload nginx
```
`install_vps.sh` performs the bootstrap step automatically when no certificate is present.

## 3. Enable Systemd Service & Hourly Backup Timer
```bash
sudo cp deploy/naturwell-outreach.service /etc/systemd/system/
sudo cp deploy/naturwell-outreach-backup.service /etc/systemd/system/
sudo cp deploy/naturwell-outreach-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now naturwell-outreach.service
sudo systemctl enable --now naturwell-outreach-backup.timer
sudo systemctl status naturwell-outreach.service --no-pager
sudo systemctl list-timers naturwell-outreach-backup.timer --no-pager
```

## 4. Manual Hot Backup Test
```bash
sudo systemctl start naturwell-outreach-backup.service
ls -lh /var/backups/naturwell-outreach/
```

## 5. Production Go-Live Smoke Test
```bash
BASE_URL="https://outreach.naturwellhealthcare.com" \
API_KEY_ADMIN="<ADMIN_API_KEY>" \
API_KEY_VIEWER="<VIEWER_API_KEY>" \
./deploy/deploy_smoke_test.sh
```
