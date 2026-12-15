#!/usr/bin/env bash
# End-to-end Docker Labnet runner for Member B experiments (E2, E4, E6, E7, E8).
# Run on Linux / WSL2 with Docker Compose v2 installed.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_FILE="$ROOT_DIR/labnet/docker-compose.yml"

cleanup() {
  docker compose -f "$COMPOSE_FILE" down --remove-orphans || true
}
trap cleanup EXIT

echo "=== [1/6] Building and starting isolated Docker labnet ==="
docker compose -f "$COMPOSE_FILE" up -d --build --force-recreate
sleep 3

echo "=== [2/6] Checking sysctl mutability & tools, and verifying tc/NAT profiles ==="
bash "$ROOT_DIR/labnet/check_env.sh"
bash "$ROOT_DIR/labnet/verify_profiles.sh"

echo "=== [3/6] Running E2 (Start burst 10s vs 60s, 5 repeats) from clients-lab ==="
docker compose -f "$COMPOSE_FILE" exec -T clients-lab \
  python experiments/exp_e2_start_burst.py --host 172.28.20.2 --port 9000 --clients 2000 --repeats 5 --windows 10,60 --backlogs 1024

echo "=== [4/6] Running E4 (TIME_WAIT persistent vs per-request) & E6 (Heterogeneous tc) ==="
docker compose -f "$COMPOSE_FILE" exec -T clients-lab \
  python experiments/exp_e4_time_wait.py --host 172.28.20.2 --port 9000 --clients 100 --requests 20 --repeats 5
docker compose -f "$COMPOSE_FILE" exec -T clients-mobile \
  python experiments/exp_e6_heterogeneous.py --host 172.28.40.2 --port 9000 --clients 200 --repeats 5

echo "=== [5/6] Running E7 (Isolated-lab SYN flood + Slowloris) & E8 (TCP tuning) ==="
docker compose -f "$COMPOSE_FILE" exec -T attacker \
  python experiments/exp_e7_security.py --host 172.28.50.2 --port 9000 --legit-clients 100 --slow-clients 50 --repeats 5 --isolated-lab --syn-flood
docker compose -f "$COMPOSE_FILE" exec -T clients-mobile \
  python experiments/exp_e8_tcp_tuning.py --host 172.28.40.2 --port 9000 --clients 100 --saves 5 --repeats 5

echo "=== [6/6] Running Member B analytical comparison ==="
python3 "$ROOT_DIR/experiments/analytical_b.py" --compare-dir "$ROOT_DIR/data/raw"

echo "Member B Docker labnet experiments complete."
