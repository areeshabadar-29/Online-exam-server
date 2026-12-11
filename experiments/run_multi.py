"""Generic multi-seed (5+ repeat) experiment runner with per-run folders (Task B6)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from experiments.process_results import aggregate_repeats
from experiments.record_settings import append_settings


def run_repeats(
    *,
    exp_name: str,
    config_name: str,
    repeats: int,
    base_seed: int,
    out_root: Path,
    run_fn: Callable[[int, Path], dict[str, Any]],
    record_env: bool = True,
) -> dict[str, Any]:
    """Execute run_fn(seed, run_dir) for `repeats` seeds and aggregate 95% CIs."""
    if record_env:
        append_settings(f"{exp_name}/{config_name}")

    config_dir = Path(out_root) / exp_name / config_name
    config_dir.mkdir(parents=True, exist_ok=True)
    runs: list[dict[str, Any]] = []

    for i in range(repeats):
        seed = base_seed + i
        run_dir = config_dir / f"run_{i + 1}_seed_{seed}"
        run_dir.mkdir(parents=True, exist_ok=True)
        res = run_fn(seed, run_dir)
        res["run_index"] = i + 1
        res["seed"] = seed
        (run_dir / "summary.json").write_text(json.dumps(res, indent=2), encoding="utf-8")
        runs.append(res)

    agg = aggregate_repeats(runs)
    agg["exp_name"] = exp_name
    agg["config_name"] = config_name
    agg["runs"] = runs
    (config_dir / "aggregated.json").write_text(json.dumps(agg, indent=2), encoding="utf-8")
    return agg
