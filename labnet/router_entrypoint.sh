#!/usr/bin/env bash
set -euo pipefail

# Ensure IPv4 forwarding is active inside router container.
sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1 || true

# Locate server-facing interface dynamically (172.28.10.x).
SERVER_IFACE="$(ip -4 -o addr show | awk '$4 ~ /^172\.28\.10\./ {print $2; exit}')"
if [ -z "$SERVER_IFACE" ]; then
  echo "ERROR: could not find server_net interface (172.28.10.x)" >&2
  exit 1
fi

# NAT MASQUERADE for campus lab subnet (172.28.20.0/24 -> single router IP 172.28.10.2).
iptables -t nat -F POSTROUTING
iptables -t nat -A POSTROUTING -s 172.28.20.0/24 -o "$SERVER_IFACE" -j MASQUERADE

# Apply downlink tc profiles on router client-facing interfaces.
/labnet/apply_profiles.sh router

echo "[router] NAT + tc profiles configured (server_iface=$SERVER_IFACE)."
/labnet/show_profiles.sh

exec sleep infinity
