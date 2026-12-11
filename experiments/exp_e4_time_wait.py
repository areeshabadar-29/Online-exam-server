"""Experiment E4: TIME_WAIT & Port Exhaustion (persistent vs per-request, close order) (Task B9)."""

from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments._server_proc import local_server
from experiments.capture import SystemCapture
from experiments.process_results import plot_time_wait_series, summarize_csv
from experiments.run_multi import run_repeats
from loadgen.runner import run_load_scenario


def check_tcp_fin_timeout() -> dict[str, Any]:
    """Read tcp_fin_timeout on Linux and document why it does not alter 60s TIME_WAIT."""
    if not sys.platform.startswith("linux"):
        return {
            "platform": sys.platform,
            "tcp_fin_timeout": "N/A (non-Linux host)",
            "note": "On Linux, tcp_fin_timeout sets FIN-WAIT-2 timeout (default 60s); TIME_WAIT is hardcoded TCP_TIMEWAIT_LEN=60s.",
        }
    try:
        val = subprocess.check_output(["sysctl", "-n", "net.ipv4.tcp_fin_timeout"], text=True).strip()
    except Exception:
        val = "unknown"
    return {
        "platform": "linux",
        "tcp_fin_timeout_s": val,
        "tcp_timewait_len_s": 60,
        "note": "Changing net.ipv4.tcp_fin_timeout alters FIN-WAIT-2 only, NOT 2MSL TIME_WAIT duration (60s).",
    }


def run_e4(
    *,
    local: bool,
    host: str,
    port: int,
    clients: int,
    requests_per_client: int,
    repeats: int,
    base_seed: int,
    out_dir: Path,
    fig_dir: Path,
) -> dict[str, Any]:
    modes = [
        ("persistent_client_close", True, "client"),
        ("per_request_client_close", False, "client"),
        ("per_request_server_close", False, "server"),
    ]
    configs_out: list[dict[str, Any]] = []
    tw_timelines: dict[str, list[tuple[float, int]]] = {}

    for label, persistent, close_mode in modes:
        timeline_sample: list[tuple[float, int]] = []

        def _one_run(seed: int, run_dir: Path) -> dict[str, Any]:
            csv_path = run_dir / "client_requests.csv"
            server_csv = run_dir / "server_metrics.csv"

            def _exec(h: str, p: int, pid: int | None) -> tuple[dict[str, Any], dict[str, Any]]:
                with SystemCapture(run_dir, port=p, interval_s=0.35, pid=pid) as cap:
                    load_res = asyncio.run(
                        run_load_scenario(
                            host=h,
                            port=p,
                            clients=clients,
                            mode="persistent" if persistent else "per_request",
                            burst_window_s=0.5,
                            group_mode="lab",
                            seed=seed,
                            persistent=persistent,
                            close_mode=close_mode,
                            num_saves=requests_per_client,
                            disconnect_prob=0.0,
                            slow_ratio=0.0,
                            max_concurrency=min(128, clients),
                            csv_out=csv_path,
                        )
                    )
                cap_sum = cap.stop()
                return load_res, cap_sum

            if local:
                extra = [
                    "--max-conns",
                    str(max(2500, clients * 4)),
                    "--max-prelogin-per-ip",
                    str(max(2500, clients * 4)),
                    "--login-rate-per-ip",
                    "5000",
                    "--session-rate",
                    "500",
                    "--read-timeout",
                    "0.25" if close_mode == "server" else "30.0",
                ]
                with local_server(extra_args=extra, metrics_csv=server_csv) as (h, p, pid):
                    load_res, cap_sum = _exec(h, p, pid)
            else:
                load_res, cap_sum = _exec(host, port, None)

            if not timeline_sample:
                for pt in cap_sum.get("timeline", []):
                    tw_cnt = int(pt.get("states", {}).get("TIME_WAIT", 0))
                    timeline_sample.append((float(pt.get("t_s", 0.0)), tw_cnt))

            summary = summarize_csv(csv_path)
            elapsed = max(0.001, float(load_res["elapsed_s"]))
            return {
                "elapsed_s": elapsed,
                "total_handshakes": int(load_res["total_handshakes"]),
                "handshakes_per_s": round(int(load_res["total_handshakes"]) / elapsed, 3),
                "connect_err": summary["connect_err"],
                "error_rate": summary["error_rate"],
                "latency_mean_ms": summary["latency_mean_ms"],
                "latency_p95_ms": summary["latency_p95_ms"],
                "peak_time_wait": int(cap_sum.get("peak_time_wait", 0)),
            }

        agg = run_repeats(
            exp_name="e4",
            config_name=label,
            repeats=repeats,
            base_seed=base_seed,
            out_root=out_dir,
            run_fn=_one_run,
        )
        agg["label"] = label
        agg["persistent"] = persistent
        agg["who_closes_first"] = close_mode
        configs_out.append(agg)
        tw_timelines[label] = timeline_sample

    fig_path = plot_time_wait_series(tw_timelines, configs_out, fig_dir / "e4_time_wait.png")
    payload = {
        "experiment": "E4_time_wait",
        "mode": "local" if local else "docker",
        "clients": clients,
        "requests_per_client": requests_per_client,
        "repeats": repeats,
        "tcp_fin_timeout_check": check_tcp_fin_timeout(),
        "configs": configs_out,
        "figure": str(fig_path),
    }
    (out_dir / "e4_summary.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="E4 TIME_WAIT and Port Exhaustion Experiment")
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--clients", type=int, default=40)
    parser.add_argument("--requests", type=int, default=10)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--base-seed", type=int, default=201)
    parser.add_argument("--out-dir", default="data/raw")
    parser.add_argument("--fig-dir", default="figures")
    args = parser.parse_args()

    res = run_e4(
        local=args.local,
        host=args.host,
        port=args.port,
        clients=args.clients,
        requests_per_client=args.requests,
        repeats=args.repeats,
        base_seed=args.base_seed,
        out_dir=Path(args.out_dir),
        fig_dir=Path(args.fig_dir),
    )
    print(json.dumps({"experiment": res["experiment"], "configs": len(res["configs"]), "figure": res["figure"]}, indent=2))


if __name__ == "__main__":
    main()
