#!/usr/bin/env bash
# Task B2 verification: verify ping RTT and iperf3 throughput for lab, hostel, and mobile.
# Usage: bash labnet/verify_profiles.sh
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_FILE="$ROOT_DIR/labnet/docker-compose.yml"
OUT_FILE="$ROOT_DIR/data/raw/profile_verification.txt"
mkdir -p "$(dirname "$OUT_FILE")"

{
  echo "=== Task B2 Path Profile Verification ($(date -u +%Y-%m-%dT%H:%M:%SZ)) ==="
  echo ""

  echo "--- Applied tc qdiscs ---"
  bash "$ROOT_DIR/labnet/show_profiles.sh" all
  echo ""

  for pair in "clients-lab:172.28.20.2" "clients-hostel:172.28.30.2" "clients-mobile:172.28.40.2"; do
    svc="${pair%%:*}"
    target="${pair##*:}"
    echo "=== Ping test from $svc -> $target (DNAT -> 172.28.10.10) ==="
    docker compose -f "$COMPOSE_FILE" exec -T "$svc" ping -c 10 -i 0.2 "$target"
    echo ""

    echo "=== iperf3 rate test from $svc -> $target (DNAT -> 172.28.10.10) ==="
    docker compose -f "$COMPOSE_FILE" exec -d server iperf3 -s -1 -p 5201 || true
    sleep 0.5
    docker compose -f "$COMPOSE_FILE" exec -T "$svc" iperf3 -c "$target" -p 5201 -t 5 || true
    echo ""
  done
} | tee "$OUT_FILE"

echo "Saved verification evidence to $OUT_FILE"
