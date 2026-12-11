#!/usr/bin/env bash
# Task B3: check sysctl mutability & inspection tools inside Docker containers and log to SETTINGS.md.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_FILE="$ROOT_DIR/labnet/docker-compose.yml"

echo "=== Checking sysctl mutability & inspection tools in exam-server and exam-attacker ==="

docker compose -f "$COMPOSE_FILE" exec -T server sh -c '
echo "[server] tools check:"
for cmd in ss nstat tcpdump pidstat iperf3 tc ip python; do
  if command -v "$cmd" >/dev/null 2>&1; then
    echo "  $cmd: OK ($(command -v "$cmd"))"
  else
    echo "  $cmd: MISSING"
  fi
done

echo "[server] sysctl read/write check:"
for key in net.core.somaxconn net.ipv4.tcp_max_syn_backlog net.ipv4.tcp_syncookies net.ipv4.tcp_keepalive_time net.ipv4.tcp_keepalive_intvl net.ipv4.tcp_keepalive_probes net.ipv4.tcp_fin_timeout net.ipv4.tcp_congestion_control; do
  val=$(sysctl -n "$key" 2>/dev/null || echo "UNAVAILABLE")
  if sysctl -w "$key=$val" >/dev/null 2>&1; then
    writable="container-writable"
  else
    writable="host-or-ro"
  fi
  echo "  $key = $val ($writable)"
done
'

docker compose -f "$COMPOSE_FILE" exec -T attacker sh -c '
echo "[attacker] tools check:"
for cmd in hping3 ss tcpdump ip python; do
  if command -v "$cmd" >/dev/null 2>&1; then
    echo "  $cmd: OK ($(command -v "$cmd"))"
  else
    echo "  $cmd: MISSING"
  fi
done
'

python3 "$ROOT_DIR/experiments/record_settings.py" --tag "docker-env-check"
