"""Experiment E6: Heterogeneous Clients (lab/hostel/mobile) & Dead-Peer Detection (Task B9)."""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments._server_proc import local_server
from experiments.analytical_b import dead_peer_detection_model
from experiments.capture import SystemCapture
from experiments.process_results import plot_heterogeneous_groups, summarize_csv
from experiments.run_multi import run_repeats
from loadgen.runner import run_load_scenario
from protocol import read_frame, write_frame


def measure_half_open_detection(read_timeout_s: float = 1.5) -> dict[str, float]:
    """Open an authenticated socket, stop sending heartbeats, and measure server timeout close."""
    extra = ["--read-timeout", str(read_timeout_s), "--prelogin-timeout", "2.0"]
    with local_server(extra_args=extra) as (h, p, _):
        with socket.create_connection((h, p), timeout=5.0) as sock:
            write_frame(
                sock,
                {"type": "LOGIN", "seq": 1, "student_id": "half-open-probe", "exam_id": "E6"},
            )
            ack = read_frame(sock)
            assert ack and ack["ok"]
            t_silent = time.perf_counter()
            sock.settimeout(read_timeout_s + 5.0)
            while True:
                data = sock.recv(1024)
                if not data:
                    break
            elapsed_s = time.perf_counter() - t_silent
    model = dead_peer_detection_model()
    return {
        "measured_heartbeat_read_timeout_s": round(elapsed_s, 3),
        "configured_read_timeout_s": read_timeout_s,
        "analytical_prod_read_timeout_s": model["app_read_timeout_worst_case_s"],
        "analytical_keepalive_worst_s": model["keepalive_worst_case_s"],
    }


def run_e6(
    *,
    local: bool,
    host: str,
    port: int,
    clients: int,
    saves: int,
    repeats: int,
    base_seed: int,
    out_dir: Path,
    fig_dir: Path,
) -> dict[str, Any]:
    last_group_stats: dict[str, dict[str, float]] = {}

    def _one_run(seed: int, run_dir: Path) -> dict[str, Any]:
        csv_path = run_dir / "client_requests.csv"
        server_csv = run_dir / "server_metrics.csv"

        if local:
            extra = [
                "--max-conns",
                str(max(2500, clients + 100)),
                "--max-prelogin-per-ip",
                str(max(2500, clients + 100)),
                "--login-rate-per-ip",
                "5000",
            ]
            with local_server(extra_args=extra, metrics_csv=server_csv) as (h, p, pid):
                with SystemCapture(run_dir, port=p, interval_s=0.5, pid=pid):
                    load_res = asyncio.run(
                        run_load_scenario(
                            host=h,
                            port=p,
                            clients=clients,
                            mode="full_exam",
                            burst_window_s=1.0,
                            group_mode="mixed",
                            seed=seed,
                            autosave_interval_s=0.05,
                            heartbeat_interval_s=0.05,
                            num_saves=saves,
                            disconnect_prob=0.05,
                            slow_ratio=0.02,
                            emulate_group_rtt=True,
                            max_concurrency=min(256, clients),
                            csv_out=csv_path,
                        )
                    )
        else:
            with SystemCapture(run_dir, port=port, interval_s=1.0):
                load_res = asyncio.run(
                    run_load_scenario(
                        host=host,
                        port=port,
                        clients=clients,
                        mode="full_exam",
                        burst_window_s=5.0,
                        group_mode="mixed",
                        seed=seed,
                        autosave_interval_s=0.2,
                        heartbeat_interval_s=0.2,
                        num_saves=saves,
                        disconnect_prob=0.05,
                        slow_ratio=0.02,
                        emulate_group_rtt=False,
                        max_concurrency=min(512, clients),
                        csv_out=csv_path,
                    )
                )

        summary = summarize_csv(csv_path)
        last_group_stats.clear()
        last_group_stats.update(summary["per_group"])
        return {
            "elapsed_s": load_res["elapsed_s"],
            "completed_clients": load_res["completed_clients"],
            "error_rate": summary["error_rate"],
            "latency_mean_ms": summary["latency_mean_ms"],
            "latency_p95_ms": summary["latency_p95_ms"],
            "jains_clients": summary["jains_clients"],
            "jains_groups": summary["jains_groups"],
            "jains_per_student_across_groups": summary["jains_per_student_across_groups"],
            "jains_lab": summary["jains_within_group"].get("lab", 1.0),
            "jains_hostel": summary["jains_within_group"].get("hostel", 1.0),
            "jains_mobile": summary["jains_within_group"].get("mobile", 1.0),
            "lab_p95_ms": summary["per_group"].get("lab", {}).get("p95_ms", 0.0),
            "hostel_p95_ms": summary["per_group"].get("hostel", {}).get("p95_ms", 0.0),
            "mobile_p95_ms": summary["per_group"].get("mobile", {}).get("p95_ms", 0.0),
        }

    agg = run_repeats(
        exp_name="e6",
        config_name="mixed_groups",
        repeats=repeats,
        base_seed=base_seed,
        out_root=out_dir,
        run_fn=_one_run,
    )
    detection = measure_half_open_detection(read_timeout_s=1.5)
    plot_det = {
        "Local half-open\n(1.5s timeout)": detection["measured_heartbeat_read_timeout_s"],
        "Prod App Heartbeat\n(read_timeout=45s)": detection["analytical_prod_read_timeout_s"],
        "Tuned Keep-Alive\n(60+10x5=110s)": detection["analytical_keepalive_worst_s"],
    }
    fig_path = plot_heterogeneous_groups(last_group_stats, plot_det, fig_dir / "e6_heterogeneous.png")
    payload = {
        "experiment": "E6_heterogeneous_clients",
        "mode": "local_emulated_rtt" if local else "docker_tc",
        "clients": clients,
        "repeats": repeats,
        "aggregated": agg,
        "last_per_group": last_group_stats,
        "detection_times_s": detection,
        "figure": str(fig_path),
    }
    (out_dir / "e6_summary.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="E6 Heterogeneous Clients & Dead-Peer Detection")
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--clients", type=int, default=100)
    parser.add_argument("--saves", type=int, default=3)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--base-seed", type=int, default=301)
    parser.add_argument("--out-dir", default="data/raw")
    parser.add_argument("--fig-dir", default="figures")
    args = parser.parse_args()

    res = run_e6(
        local=args.local,
        host=args.host,
        port=args.port,
        clients=args.clients,
        saves=args.saves,
        repeats=args.repeats,
        base_seed=args.base_seed,
        out_dir=Path(args.out_dir),
        fig_dir=Path(args.fig_dir),
    )
    print(json.dumps({"experiment": res["experiment"], "jains_clients_mean": res["aggregated"]["jains_clients_mean"], "figure": res["figure"]}, indent=2))


if __name__ == "__main__":
    main()
