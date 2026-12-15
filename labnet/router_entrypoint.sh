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

# Add per-group SNAT source aliases on server_net so every internal:true bridge
# keeps intra-subnet addressing while lab clients still share one NAT IP (172.28.10.2).
ip addr add 172.28.10.3/24 dev "$SERVER_IFACE" 2>/dev/null || true
ip addr add 172.28.10.4/24 dev "$SERVER_IFACE" 2>/dev/null || true
ip addr add 172.28.10.5/24 dev "$SERVER_IFACE" 2>/dev/null || true

iptables -t nat -F PREROUTING
iptables -t nat -F POSTROUTING

# DNAT each subnet's router endpoint to exam-server (172.28.10.10).
iptables -t nat -A PREROUTING -d 172.28.20.2 -j DNAT --to-destination 172.28.10.10
iptables -t nat -A PREROUTING -d 172.28.30.2 -j DNAT --to-destination 172.28.10.10
iptables -t nat -A PREROUTING -d 172.28.40.2 -j DNAT --to-destination 172.28.10.10
iptables -t nat -A PREROUTING -d 172.28.50.2 -j DNAT --to-destination 172.28.10.10

# NAT MASQUERADE/SNAT: all clients-lab IPs share 172.28.10.2; other groups get distinct IPs.
iptables -t nat -A POSTROUTING -s 172.28.20.0/24 -o "$SERVER_IFACE" -j SNAT --to-source 172.28.10.2
iptables -t nat -A POSTROUTING -s 172.28.30.0/24 -o "$SERVER_IFACE" -j SNAT --to-source 172.28.10.3
iptables -t nat -A POSTROUTING -s 172.28.40.0/24 -o "$SERVER_IFACE" -j SNAT --to-source 172.28.10.4
iptables -t nat -A POSTROUTING -s 172.28.50.0/24 -o "$SERVER_IFACE" -j SNAT --to-source 172.28.10.5

# Apply downlink tc profiles on router client-facing interfaces.
/labnet/apply_profiles.sh router

echo "[router] NAT + tc profiles configured (server_iface=$SERVER_IFACE)."
/labnet/show_profiles.sh

exec sleep infinity
