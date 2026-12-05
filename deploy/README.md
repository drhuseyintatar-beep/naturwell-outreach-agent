# Naturwell Outreach Agent — Hostinger VPS Deployment Guide

## 1. Prerequisites & Directories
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
Issue a TLS certificate via Certbot and install `deploy/nginx-naturwell-outreach.conf`:
```bash
sudo apt-get update && sudo apt-get install -y nginx certbot python3-certbot-nginx sqlite3
sudo certbot --nginx -d outreach.naturwellhealthcare.online
sudo cp deploy/nginx-naturwell-outreach.conf /etc/nginx/sites-available/naturwell-outreach
sudo ln -sf /etc/nginx/sites-available/naturwell-outreach /etc/nginx/sites-enabled/naturwell-outreach
sudo nginx -t && sudo systemctl reload nginx
```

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
BASE_URL="https://outreach.naturwellhealthcare.online" \
API_KEY_ADMIN="<ADMIN_API_KEY>" \
API_KEY_VIEWER="<VIEWER_API_KEY>" \
./deploy/deploy_smoke_test.sh
```
