#!/usr/bin/env bash
set -euo pipefail

ROUTER_IP="${ROUTER_IP:-}"
CLIENT_GROUP="${CLIENT_GROUP:-lab}"

if [ -n "$ROUTER_IP" ]; then
  ip route add 172.28.10.0/24 via "$ROUTER_IP" 2>/dev/null || true
fi

# Optional secondary source IP aliases for multi-IP load generation.
DEV="$(ip -4 -o addr show | awk '$2 != "lo" {print $2; exit}')"
if [ -n "${EXTRA_IPS:-}" ] && [ -n "$DEV" ]; then
  IFS=',' read -ra ADDRS <<< "$EXTRA_IPS"
  for cidr in "${ADDRS[@]}"; do
    ip addr add "$cidr" dev "$DEV" 2>/dev/null || true
  done
fi

# Widen ephemeral port range & raise open-file limit where kernel permits.
sysctl -w net.ipv4.ip_local_port_range="1024 65535" >/dev/null 2>&1 || true
ulimit -n 65535 2>/dev/null || true

# Apply uplink tc profile for this client group (if script is installed).
if [ -x /app/labnet/apply_profiles.sh ] && [ "$CLIENT_GROUP" != "attacker" ]; then
  /app/labnet/apply_profiles.sh client "$CLIENT_GROUP" || true
fi

exec "$@"
