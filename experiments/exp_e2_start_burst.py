"""Experiment E2: Start Burst (10s vs 60s login burst, listen backlog & somaxconn sweep) (Task B8)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments._server_proc import local_server
from experiments.capture import SystemCapture
from experiments.process_results import load_csv_rows, plot_setup_histogram, summarize_csv
from experiments.run_multi import run_repeats
from loadgen.runner import run_load_scenario


def _extract_connect_latencies(csv_path: Path) -> list[float]:
    lats: list[float] = []
    for row in load_csv_rows(csv_path):
        if row.get("request_type") == "CONNECT" and row.get("result") == "ok":
            lats.append(float(row["latency_ms"]))
    return lats


def run_e2(
    *,
    local: bool,
    host: str,
    port: int,
    clients: int,
    repeats: int,
    base_seed: int,
    windows: list[float],
    backlogs: list[int],
    out_dir: Path,
    fig_dir: Path,
) -> dict[str, Any]:
    configs_out: list[dict[str, Any]] = []
    setup_series: dict[str, list[float]] = {}

    for window_s in windows:
        for backlog in backlogs:
            cfg_name = f"win_{window_s:g}s_backlog_{backlog}"
            setup_samples_all: list[float] = []

            def _one_run(seed: int, run_dir: Path) -> dict[str, Any]:
                csv_path = run_dir / "client_requests.csv"
                server_csv = run_dir / "server_metrics.csv"

                if local:
                    extra = [
                        "--backlog",
                        str(backlog),
                        "--max-conns",
                        str(max(2500, clients + 100)),
                        "--max-prelogin-per-ip",
                        str(max(2500, clients + 100)),
                        "--login-rate-per-ip",
                        "5000",
                    ]
                    with local_server(extra_args=extra, metrics_csv=server_csv) as (h, p, pid):
                        with SystemCapture(run_dir, port=p, interval_s=0.5, pid=pid) as cap:
                            load_res = asyncio.run(
                                run_load_scenario(
                                    host=h,
                                    port=p,
                                    clients=clients,
                                    mode="login_burst",
                                    arrival_mode="poisson",
                                    burst_window_s=window_s,
                                    group_mode="mixed",
                                    seed=seed,
                                    max_concurrency=min(512, max(64, clients)),
                                    csv_out=csv_path,
                                )
                            )
                        cap_sum = cap.samples[-1] if cap.samples else {}
                else:
                    with SystemCapture(run_dir, port=port, interval_s=1.0) as cap:
                        load_res = asyncio.run(
                            run_load_scenario(
                                host=host,
                                port=port,
                                clients=clients,
                                mode="login_burst",
                                arrival_mode="poisson",
                                burst_window_s=window_s,
                                group_mode="mixed",
                                seed=seed,
                                max_concurrency=min(512, max(64, clients)),
                                csv_out=csv_path,
                            )
                        )
                    cap_sum = cap.samples[-1] if cap.samples else {}

                summary = summarize_csv(csv_path)
                nstat = cap_sum.get("nstat", {}) if isinstance(cap_sum, dict) else {}
                setup_lats = _extract_connect_latencies(csv_path)
                setup_samples_all.extend(setup_lats)
                return {
                    "elapsed_s": load_res["elapsed_s"],
                    "completed_clients": load_res["completed_clients"],
                    "failed_clients": load_res["failed_clients"],
                    "error_rate": summary["error_rate"],
                    "latency_mean_ms": summary["latency_mean_ms"],
                    "latency_p95_ms": summary["latency_p95_ms"],
                    "setup_mean_ms": summary["setup_mean_ms"],
                    "setup_p95_ms": summary["setup_p95_ms"],
                    "setup_p99_ms": summary["setup_p99_ms"],
                    "listen_overflows": int(nstat.get("TcpExtListenOverflows", 0)),
                    "listen_drops": int(nstat.get("TcpExtListenDrops", 0)),
                }

            agg = run_repeats(
                exp_name="e2",
                config_name=cfg_name,
                repeats=repeats,
                base_seed=base_seed,
                out_root=out_dir,
                run_fn=_one_run,
            )
            agg["window_s"] = window_s
            agg["backlog"] = backlog
            configs_out.append(agg)
            setup_series[f"W={window_s:g}s, backlog={backlog}"] = setup_samples_all

    fig_path = plot_setup_histogram(
        setup_series,
        "E2: Start Burst TCP Setup Time",
        fig_dir / "e2_start_burst.png",
    )
    payload = {
        "experiment": "E2_start_burst",
        "mode": "local" if local else "docker",
        "clients": clients,
        "repeats": repeats,
        "configs": configs_out,
        "figure": str(fig_path),
    }
    (out_dir / "e2_summary.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="E2 Start Burst Experiment")
    parser.add_argument("--local", action="store_true", help="Spawn local server_async.py")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--clients", type=int, default=2000)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--base-seed", type=int, default=101)
    parser.add_argument("--windows", default="10,60", help="Comma-separated burst windows (s)")
    parser.add_argument("--backlogs", default="16,128,1024", help="Comma-separated listen backlogs")
    parser.add_argument("--out-dir", default="data/raw")
    parser.add_argument("--fig-dir", default="figures")
    args = parser.parse_args()

    wins = [float(x.strip()) for x in args.windows.split(",") if x.strip()]
    bl = [int(x.strip()) for x in args.backlogs.split(",") if x.strip()]
    res = run_e2(
        local=args.local,
        host=args.host,
        port=args.port,
        clients=args.clients,
        repeats=args.repeats,
        base_seed=args.base_seed,
        windows=wins,
        backlogs=bl,
        out_dir=Path(args.out_dir),
        fig_dir=Path(args.fig_dir),
    )
    print(json.dumps({"experiment": res["experiment"], "configs": len(res["configs"]), "figure": res["figure"]}, indent=2))


if __name__ == "__main__":
    main()
