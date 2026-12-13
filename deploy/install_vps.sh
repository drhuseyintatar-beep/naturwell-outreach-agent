#!/usr/bin/env bash
set -euo pipefail

# Naturwell Outreach Agent — Idempotent Hostinger VPS Installer
# Usage: sudo ./deploy/install_vps.sh

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Please run as root (e.g. sudo ./deploy/install_vps.sh)." >&2
  exit 1
fi

APP_USER="naturwell"
APP_GROUP="naturwell"
APP_DIR="/opt/naturwell-outreach-agent"
DATA_DIR="/var/lib/naturwell-outreach"
BACKUP_DIR="/var/backups/naturwell-outreach"
CERTBOT_DIR="/var/www/certbot"
SYSTEMD_DIR="/etc/systemd/system"
NGINX_AVAILABLE="/etc/nginx/sites-available/naturwell-outreach"
NGINX_ENABLED="/etc/nginx/sites-enabled/naturwell-outreach"
DEFAULT_DOMAIN="outreach.naturwellhealthcare.com"
DOMAIN="${DOMAIN:-${DEFAULT_DOMAIN}}"
# Operator IPs/CIDRs allowed to reach the Control Center and API, space or comma
# separated (e.g. ADMIN_ALLOWED_IPS="203.0.113.10 198.51.100.0/24").
# /unsubscribe and /health stay public. Empty = no IP restriction (warned below).
ADMIN_ALLOWED_IPS="${ADMIN_ALLOWED_IPS:-}"
NGINX_ALLOWLIST="/etc/nginx/snippets/naturwell-outreach-allowlist.conf"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

echo "[1/7] Ensuring system user '${APP_USER}' and runtime directories..."
if ! id -u "${APP_USER}" >/dev/null 2>&1; then
  useradd --system --home "${APP_DIR}" --shell /usr/sbin/nologin "${APP_USER}"
fi

mkdir -p "${APP_DIR}" "${DATA_DIR}" "${BACKUP_DIR}" "${CERTBOT_DIR}"

if [[ "${SOURCE_DIR}" != "${APP_DIR}" ]]; then
  echo "      Syncing repository files from ${SOURCE_DIR} to ${APP_DIR}..."
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --exclude='.venv' --exclude='.env' --exclude='data' --exclude='node_modules' "${SOURCE_DIR}/" "${APP_DIR}/"
  else
    cp -a "${SOURCE_DIR}/naturwell" "${SOURCE_DIR}/main.py" "${SOURCE_DIR}/requirements.txt" "${SOURCE_DIR}/deploy" "${APP_DIR}/"
  fi
fi

chown -R "${APP_USER}:${APP_GROUP}" "${APP_DIR}" "${DATA_DIR}" "${BACKUP_DIR}"
chmod 750 "${DATA_DIR}" "${BACKUP_DIR}"

echo "[2/7] Creating/updating Python virtual environment and verifying dependencies..."
if [[ ! -x "${APP_DIR}/.venv/bin/python" ]]; then
  python3 -m venv "${APP_DIR}/.venv"
fi
"${APP_DIR}/.venv/bin/pip" install --upgrade pip
"${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt"
"${APP_DIR}/.venv/bin/pip" check
chown -R "${APP_USER}:${APP_GROUP}" "${APP_DIR}/.venv"

echo "[3/7] Bootstrapping production environment file (${APP_DIR}/.env)..."
ENV_FILE="${APP_DIR}/.env"
ENV_TEMPLATE="${APP_DIR}/deploy/.env.production.example"
if [[ ! -f "${ENV_FILE}" ]]; then
  if [[ ! -f "${ENV_TEMPLATE}" ]]; then
    echo "ERROR: Missing template ${ENV_TEMPLATE}" >&2
    exit 1
  fi
  cp "${ENV_TEMPLATE}" "${ENV_FILE}"
  DOMAIN="${DOMAIN}" python3 - "${ENV_FILE}" <<'PYEOF'
import os
import pathlib
import secrets
import sys

env_path = pathlib.Path(sys.argv[1])
text = env_path.read_text(encoding="utf-8")
replacements = {
    "AUTH_SECRET_KEY=REPLACE_WITH_64_CHAR_HEX_SECRET": f"AUTH_SECRET_KEY={secrets.token_hex(32)}",
    "API_KEY_ADMIN=REPLACE_WITH_ADMIN_API_KEY": f"API_KEY_ADMIN={secrets.token_hex(32)}",
    "API_KEY_OPERATOR=REPLACE_WITH_OPERATOR_API_KEY": f"API_KEY_OPERATOR={secrets.token_hex(32)}",
    "API_KEY_REVIEWER=REPLACE_WITH_REVIEWER_API_KEY": f"API_KEY_REVIEWER={secrets.token_hex(32)}",
    "API_KEY_VIEWER=REPLACE_WITH_VIEWER_API_KEY": f"API_KEY_VIEWER={secrets.token_hex(32)}",
    "UNSUBSCRIBE_SECRET=REPLACE_WITH_64_CHAR_HEX_SECRET": f"UNSUBSCRIBE_SECRET={secrets.token_hex(32)}",
    "PUBLIC_BASE_URL=https://outreach.naturwellhealthcare.com": f"PUBLIC_BASE_URL=https://{os.environ['DOMAIN']}",
}
for old, new in replacements.items():
    if old not in text:
        raise RuntimeError(f"Expected placeholder not found in template: {old}")
    text = text.replace(old, new, 1)
env_path.write_text(text, encoding="utf-8")
PYEOF
  echo "      Generated new ${ENV_FILE} with fresh cryptographic keys (not printed)."
else
  echo "      Existing ${ENV_FILE} found; preserving without overwriting."
fi
chmod 600 "${ENV_FILE}"
chown "${APP_USER}:${APP_GROUP}" "${ENV_FILE}"

echo "[4/7] Installing systemd service and hourly SQLite backup timer..."
cp "${APP_DIR}/deploy/naturwell-outreach.service" "${SYSTEMD_DIR}/naturwell-outreach.service"
cp "${APP_DIR}/deploy/naturwell-outreach-backup.service" "${SYSTEMD_DIR}/naturwell-outreach-backup.service"
cp "${APP_DIR}/deploy/naturwell-outreach-backup.timer" "${SYSTEMD_DIR}/naturwell-outreach-backup.timer"
cp "${APP_DIR}/deploy/naturwell-outreach-bounces.service" "${SYSTEMD_DIR}/naturwell-outreach-bounces.service"
cp "${APP_DIR}/deploy/naturwell-outreach-bounces.timer" "${SYSTEMD_DIR}/naturwell-outreach-bounces.timer"
systemctl daemon-reload
systemctl enable --now naturwell-outreach.service
systemctl enable --now naturwell-outreach-backup.timer
systemctl enable --now naturwell-outreach-bounces.timer

echo "[5/7] Configuring Nginx site..."
# The full site config references the Let's Encrypt certificate, so nginx refuses
# to load it (and certbot cannot run) until that certificate exists. On a fresh
# server, install an HTTP-only bootstrap site that serves the ACME challenge,
# obtain the certificate with the webroot method, then switch to the full site.
mkdir -p "$(dirname "${NGINX_ALLOWLIST}")"
if [[ -n "${ADMIN_ALLOWED_IPS}" ]]; then
  # Validate every entry before touching the live snippet, so a typo on a re-run
  # cannot leave an empty (open) allowlist behind for the next nginx reload.
  for ip in ${ADMIN_ALLOWED_IPS//,/ }; do
    if [[ ! "${ip}" =~ ^[0-9A-Fa-f:.]+(/[0-9]{1,3})?$ ]]; then
      echo "ERROR: ADMIN_ALLOWED_IPS entry '${ip}' is not an IP address or CIDR." >&2
      exit 1
    fi
  done
  ALLOWLIST_TMP="$(mktemp "${NGINX_ALLOWLIST}.XXXXXX")"
  {
    echo "# Generated by deploy/install_vps.sh from ADMIN_ALLOWED_IPS. Re-run the installer to change it."
    for ip in ${ADMIN_ALLOWED_IPS//,/ }; do
      echo "allow ${ip};"
    done
    echo "deny all;"
  } > "${ALLOWLIST_TMP}"
  chmod 644 "${ALLOWLIST_TMP}"
  mv -f "${ALLOWLIST_TMP}" "${NGINX_ALLOWLIST}"
  echo "      Control Center/API limited to: ${ADMIN_ALLOWED_IPS}"
elif [[ -f "${NGINX_ALLOWLIST}" ]] && grep -q '^deny all;' "${NGINX_ALLOWLIST}"; then
  echo "      Keeping existing IP allowlist ${NGINX_ALLOWLIST} (set ADMIN_ALLOWED_IPS to replace it)."
else
  echo "# No operator IP restriction. Re-run install_vps.sh with ADMIN_ALLOWED_IPS set to enable one." > "${NGINX_ALLOWLIST}"
  echo "WARN: ADMIN_ALLOWED_IPS is empty: the Control Center and API are reachable from any IP" >&2
  echo "      (API keys are still required). Recommended: re-run with" >&2
  echo "      sudo ADMIN_ALLOWED_IPS=\"<your static IP>\" DOMAIN=${DOMAIN} ./deploy/install_vps.sh" >&2
fi

if [[ -f "/etc/letsencrypt/live/${DOMAIN}/fullchain.pem" ]]; then
  sed "s/${DEFAULT_DOMAIN}/${DOMAIN}/g" "${APP_DIR}/deploy/nginx-naturwell-outreach.conf" > "${NGINX_AVAILABLE}"
  ln -sf "${NGINX_AVAILABLE}" "${NGINX_ENABLED}"
  nginx -t
  systemctl reload nginx
else
  sed "s/${DEFAULT_DOMAIN}/${DOMAIN}/g" "${APP_DIR}/deploy/nginx-naturwell-outreach-bootstrap.conf" > "${NGINX_AVAILABLE}"
  ln -sf "${NGINX_AVAILABLE}" "${NGINX_ENABLED}"
  nginx -t
  systemctl reload nginx
  echo "WARN: TLS certificate not yet present for ${DOMAIN}; an HTTP-only bootstrap site is active." >&2
  echo "      1) sudo certbot certonly --webroot -w ${CERTBOT_DIR} -d ${DOMAIN}" >&2
  echo "      2) re-run: sudo DOMAIN=${DOMAIN} ./deploy/install_vps.sh" >&2
fi

echo "[6/7] Waiting for local backend on http://127.0.0.1:8000/health..."
READY=0
for _ in $(seq 1 30); do
  if curl -sf "http://127.0.0.1:8000/health" >/dev/null 2>&1; then
    READY=1
    break
  fi
  sleep 0.5
done
if [[ "${READY}" -ne 1 ]]; then
  echo "ERROR: Service did not become healthy on http://127.0.0.1:8000/health." >&2
  systemctl status naturwell-outreach.service --no-pager || true
  exit 1
fi

echo "[7/7] Running 8-gate go-live smoke verification against http://127.0.0.1:8000..."
chmod +x "${APP_DIR}/deploy/deploy_smoke_test.sh"
API_KEY_ADMIN="$(python3 -c '
import sys
for line in open(sys.argv[1], encoding="utf-8"):
    s = line.strip()
    if s.startswith("API_KEY_ADMIN="):
        print(s.split("=", 1)[1].strip().strip("\"\x27"))
        break
' "${ENV_FILE}")"
API_KEY_VIEWER="$(python3 -c '
import sys
for line in open(sys.argv[1], encoding="utf-8"):
    s = line.strip()
    if s.startswith("API_KEY_VIEWER="):
        print(s.split("=", 1)[1].strip().strip("\"\x27"))
        break
' "${ENV_FILE}")"

if [[ -z "${API_KEY_ADMIN}" || -z "${API_KEY_VIEWER}" ]]; then
  echo "ERROR: API_KEY_ADMIN or API_KEY_VIEWER could not be read from ${ENV_FILE}." >&2
  exit 1
fi

BASE_URL="http://127.0.0.1:8000" \
API_KEY_ADMIN="${API_KEY_ADMIN}" \
API_KEY_VIEWER="${API_KEY_VIEWER}" \
"${APP_DIR}/deploy/deploy_smoke_test.sh"

echo "SUCCESS: Hostinger VPS installation and smoke tests completed."
