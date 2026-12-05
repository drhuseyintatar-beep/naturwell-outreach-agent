#!/usr/bin/env bash
set -euo pipefail

# Naturwell Outreach Agent — Idempotent UFW & Fail2Ban Network Hardening
# Usage: sudo ./deploy/setup_firewall_and_fail2ban.sh

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Please run as root (e.g. sudo ./deploy/setup_firewall_and_fail2ban.sh)." >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FAIL2BAN_SRC="${SCRIPT_DIR}/fail2ban-naturwell.conf"
FAIL2BAN_DEST="/etc/fail2ban/jail.d/naturwell-outreach.conf"

if [[ ! -f "${FAIL2BAN_SRC}" ]]; then
  echo "ERROR: Missing Fail2Ban config ${FAIL2BAN_SRC}" >&2
  exit 1
fi

echo "[1/2] Applying idempotent UFW firewall rules (22/tcp, 80/tcp, 443/tcp only)..."
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment 'OpenSSH'
ufw allow 80/tcp comment 'HTTP ACME and HTTPS redirect'
ufw allow 443/tcp comment 'HTTPS TLS'
ufw --force enable
ufw status verbose

echo "[2/2] Installing and verifying Fail2Ban jail (${FAIL2BAN_DEST})..."
mkdir -p /etc/fail2ban/jail.d
cp "${FAIL2BAN_SRC}" "${FAIL2BAN_DEST}"
chmod 644 "${FAIL2BAN_DEST}"
fail2ban-client -t
systemctl enable --now fail2ban
systemctl restart fail2ban
fail2ban-client status naturwell-auth-abuse || true

echo "SUCCESS: UFW firewall and Fail2Ban auth-abuse protection active."
