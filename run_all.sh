#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  PYTHON_BIN="python"
fi

echo "=== [1/8] Recording environment settings to SETTINGS.md ==="
"$PYTHON_BIN" experiments/record_settings.py --tag "run_all"

echo "=== [2/8] Running Member A + Member B pytest suite ==="
"$PYTHON_BIN" -m pytest -v

echo "=== [3/8] Running E5 zero-loss disconnect + crash recovery ==="
"$PYTHON_BIN" experiments/verify_e5_zero_loss.py --server server_async.py --flush-policy group_commit

echo "=== [4/8] Running E7 defense verification ==="
"$PYTHON_BIN" experiments/verify_e7_defense.py

echo "=== [5/8] Running E1 & E3 local benchmarks (5 repeats, 95% CI) ==="
"$PYTHON_BIN" experiments/run_e1_e3_local.py --repeats 5 --out-json data/raw/e1_e3_local.json --fig-dir figures

echo "=== [6/8] Running Member A analytical queue model comparison ==="
"$PYTHON_BIN" experiments/analytical_a.py --compare-json data/raw/e1_e3_local.json

if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && [ "${USE_DOCKER:-0}" = "1" ]; then
  echo "=== [7/8] Running Member B Docker/tc/NAT/hping3 experiments (E2, E4, E6, E7, E8) ==="
  bash experiments/docker_run_all_b.sh
else
  echo "=== [7/8] Running Member B local 5-repeat benchmarks (E2, E4, E6, E7, E8) ==="
  "$PYTHON_BIN" experiments/exp_e2_start_burst.py --local --clients 80 --repeats 5 --windows 1.0,3.0 --backlogs 8,64
  "$PYTHON_BIN" experiments/exp_e4_time_wait.py --local --clients 30 --requests 8 --repeats 5
  "$PYTHON_BIN" experiments/exp_e6_heterogeneous.py --local --clients 60 --repeats 5 --saves 3
  "$PYTHON_BIN" experiments/exp_e7_security.py --local --legit-clients 30 --slow-clients 12 --repeats 5
  "$PYTHON_BIN" experiments/exp_e8_tcp_tuning.py --local --clients 40 --saves 4 --repeats 5
fi

echo "=== [8/8] Running Member B analytical model comparison ==="
"$PYTHON_BIN" experiments/analytical_b.py --compare-dir data/raw

echo "End-to-end verification (Member A + Member B) completed."
