#!/usr/bin/env bash
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"
if ! command -v "$PYTHON_BIN" >/dev/null 2>&1; then
  PYTHON_BIN="python"
fi

echo "=== [1/5] Running Member A pytest suite ==="
"$PYTHON_BIN" -m pytest -v

echo "=== [2/5] Running E5 zero-loss disconnect + crash recovery ==="
"$PYTHON_BIN" experiments/verify_e5_zero_loss.py --server server_async.py --flush-policy group_commit

echo "=== [3/5] Running E7 defense verification ==="
"$PYTHON_BIN" experiments/verify_e7_defense.py

echo "=== [4/5] Running E1 & E3 local benchmarks (5 repeats, 95% CI) ==="
"$PYTHON_BIN" experiments/run_e1_e3_local.py --repeats 5 --out-json data/raw/e1_e3_local.json --fig-dir figures

echo "=== [5/5] Running Member A analytical queue model comparison ==="
"$PYTHON_BIN" experiments/analytical_a.py --compare-json data/raw/e1_e3_local.json

echo "Member A end-to-end verification completed."
echo "Hook: Member B's Docker/tc experiments (E2, E4, E6, E8) can be invoked here once labnet/ is merged."
