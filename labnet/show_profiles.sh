#!/usr/bin/env bash
set -euo pipefail

# Works inside a container (prints local qdiscs/NAT) or on the host with "all" argument.
if [ "${1:-}" = "all" ]; then
  COMPOSE_FILE="$(cd "$(dirname "$0")" && pwd)/docker-compose.yml"
  for svc in router clients-lab clients-hostel clients-mobile; do
    echo "=== $svc ==="
    docker compose -f "$COMPOSE_FILE" exec -T "$svc" tc -s qdisc show
  done
  echo "=== router NAT table ==="
  docker compose -f "$COMPOSE_FILE" exec -T router iptables -t nat -L -n -v
  exit 0
fi

echo "--- ip -4 addr ---"
ip -4 -o addr show
echo "--- tc -s qdisc show ---"
tc -s qdisc show
if command -v iptables >/dev/null 2>&1; then
  echo "--- iptables nat POSTROUTING ---"
  iptables -t nat -L POSTROUTING -n -v 2>/dev/null || true
fi
