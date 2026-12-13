#!/usr/bin/env bash
set -euo pipefail

# Naturwell Outreach Agent — one-shot setup for a fresh Ubuntu 22.04/24.04 VPS.
#
# Run as root on the new server:
#   curl -fsSL https://raw.githubusercontent.com/drhuseyintatar-beep/naturwell-outreach-agent/main/deploy/bootstrap_server.sh -o bootstrap_server.sh
#   sudo DOMAIN=outreach.naturwellhealthcare.com ADMIN_ALLOWED_IPS="<your static IP>" bash bootstrap_server.sh
#
# ADMIN_ALLOWED_IPS (space or comma separated IPs/CIDRs) limits the Control Center
# and API to those addresses; /unsubscribe and /health stay public.
#
# Steps: OS packages -> firewall/Fail2Ban -> app install (HTTP-only bootstrap
# site) -> Let's Encrypt certificate (interactive: certbot asks for your e-mail
# and terms consent) -> full HTTPS site. Safe to re-run.
#
# Live e-mail sending stays OFF (OUTREACH_EXECUTION_ENABLED=false,
# OUTREACH_SEND_KILL_SWITCH=true) until you change it yourself.

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: run as root (sudo)." >&2
  exit 1
fi

DOMAIN="${DOMAIN:-outreach.naturwellhealthcare.com}"
REPO_URL="${REPO_URL:-https://github.com/drhuseyintatar-beep/naturwell-outreach-agent.git}"
REPO_REF="${REPO_REF:-main}"
SRC_DIR="/opt/src/naturwell-outreach-agent"

echo "== Naturwell Outreach Agent bootstrap for ${DOMAIN} =="

echo "[1/5] Installing OS packages..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y git python3 python3-venv python3-pip nginx certbot sqlite3 rsync ufw fail2ban curl dnsutils

echo "[2/5] Fetching application source (${REPO_REF})..."
if [[ -d "${SRC_DIR}/.git" ]]; then
  git -C "${SRC_DIR}" fetch --depth 1 origin "${REPO_REF}"
  git -C "${SRC_DIR}" checkout -q FETCH_HEAD
else
  mkdir -p "$(dirname "${SRC_DIR}")"
  git clone --depth 1 --branch "${REPO_REF}" "${REPO_URL}" "${SRC_DIR}"
fi

echo "[3/5] Firewall (22, 80, 443 only) and Fail2Ban..."
bash "${SRC_DIR}/deploy/setup_firewall_and_fail2ban.sh"

echo "[4/5] Installing the application..."
DOMAIN="${DOMAIN}" ADMIN_ALLOWED_IPS="${ADMIN_ALLOWED_IPS:-}" bash "${SRC_DIR}/deploy/install_vps.sh"

echo "[5/5] TLS certificate..."
if [[ -f "/etc/letsencrypt/live/${DOMAIN}/fullchain.pem" ]]; then
  echo "      Certificate already present."
else
  server_ips="$(hostname -I 2>/dev/null || true)"
  dns_ips="$(dig +short A "${DOMAIN}" 2>/dev/null | tr '\n' ' ' || true)"
  match=0
  for ip in ${dns_ips}; do
    [[ " ${server_ips} " == *" ${ip} "* ]] && match=1
  done
  if [[ "${match}" -ne 1 ]]; then
    echo "WARN: ${DOMAIN} does not resolve to this server yet (DNS: '${dns_ips:-none}', server: '${server_ips}')." >&2
    echo "      Add an A record for ${DOMAIN} pointing to this server, wait for DNS, then re-run this script." >&2
    exit 2
  fi
  certbot certonly --webroot -w /var/www/certbot -d "${DOMAIN}"
  DOMAIN="${DOMAIN}" ADMIN_ALLOWED_IPS="${ADMIN_ALLOWED_IPS:-}" bash "${SRC_DIR}/deploy/install_vps.sh"
fi

echo
echo "DONE: https://${DOMAIN}/control-center"
echo "Sign in with the admin API key. Read it yourself on the server (it is not printed here):"
echo "  sudo grep '^API_KEY_ADMIN=' /opt/naturwell-outreach-agent/.env"
