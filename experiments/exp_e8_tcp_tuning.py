"""Experiment E8: TCP Tuning (TCP_NODELAY, socket buffers, optional congestion control) (Task B9)."""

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
from experiments.process_results import load_csv_rows, plot_tcp_tuning, summarize_csv
from experiments.run_multi import run_repeats
from loadgen.runner import run_load_scenario


def _mean_for_type(csv_path: Path, req_type: str) -> float:
    vals = [
        float(r["latency_ms"])
        for r in load_csv_rows(csv_path)
        if r.get("request_type") == req_type and r.get("result") == "ok"
    ]
    return (sum(vals) / len(vals)) if vals else 0.0


def run_e8(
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
    configs: list[tuple[str, bool, int | None]] = [
        ("nodelay_on_default_buf", True, None),
        ("nodelay_off_nagle", False, None),
        ("nodelay_on_buf_16k", True, 16384),
        ("nodelay_on_buf_256k", True, 262144),
    ]
    rows_out: list[dict[str, Any]] = []

    for label, nodelay, buf_bytes in configs:

        def _one_run(seed: int, run_dir: Path) -> dict[str, Any]:
            csv_path = run_dir / "client_requests.csv"
            server_csv = run_dir / "server_metrics.csv"

            def _exec(h: str, p: int, pid: int | None) -> dict[str, Any]:
                with SystemCapture(run_dir, port=p, interval_s=0.5, pid=pid):
                    return asyncio.run(
                        run_load_scenario(
                            host=h,
                            port=p,
                            clients=clients,
                            mode="persistent",
                            burst_window_s=0.5,
                            group_mode="mixed",
                            seed=seed,
                            tcp_nodelay=nodelay,
                            recv_buf_bytes=buf_bytes,
                            send_buf_bytes=buf_bytes,
                            num_saves=saves,
                            disconnect_prob=0.0,
                            slow_ratio=0.0,
                            max_concurrency=min(256, clients),
                            csv_out=csv_path,
                        )
                    )

            if local:
                extra = [
                    "--max-conns",
                    str(max(2500, clients + 100)),
                    "--max-prelogin-per-ip",
                    str(max(2500, clients + 100)),
                    "--login-rate-per-ip",
                    "5000",
                ]
                if not nodelay:
                    extra.append("--no-nodelay")
                if buf_bytes is not None:
                    extra.extend(["--recv-buf", str(buf_bytes), "--send-buf", str(buf_bytes)])
                with local_server(extra_args=extra, metrics_csv=server_csv) as (h, p, pid):
                    load_res = _exec(h, p, pid)
            else:
                load_res = _exec(host, port, None)

            summary = summarize_csv(csv_path)
            return {
                "elapsed_s": load_res["elapsed_s"],
                "goodput_rps": summary["goodput_rps"],
                "latency_mean_ms": summary["latency_mean_ms"],
                "latency_p95_ms": summary["latency_p95_ms"],
                "latency_p99_ms": summary["latency_p99_ms"],
                "get_paper_mean_ms": round(_mean_for_type(csv_path, "GET_PAPER"), 3),
                "save_mean_ms": round(_mean_for_type(csv_path, "SAVE"), 3),
                "jains_clients": summary["jains_clients"],
                "error_rate": summary["error_rate"],
            }

        agg = run_repeats(
            exp_name="e8",
            config_name=label,
            repeats=repeats,
            base_seed=base_seed,
            out_root=out_dir,
            run_fn=_one_run,
        )
        agg["label"] = label
        agg["tcp_nodelay"] = nodelay
        agg["buf_bytes"] = buf_bytes
        rows_out.append(agg)

    fig_path = plot_tcp_tuning(rows_out, fig_dir / "e8_tcp_tuning.png")
    payload = {
        "experiment": "E8_tcp_tuning",
        "mode": "local" if local else "docker",
        "clients": clients,
        "saves": saves,
        "repeats": repeats,
        "configs": rows_out,
        "figure": str(fig_path),
    }
    (out_dir / "e8_summary.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="E8 TCP Tuning Experiment")
    parser.add_argument("--local", action="store_true")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--clients", type=int, default=60)
    parser.add_argument("--saves", type=int, default=5)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--base-seed", type=int, default=501)
    parser.add_argument("--out-dir", default="data/raw")
    parser.add_argument("--fig-dir", default="figures")
    args = parser.parse_args()

    res = run_e8(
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
    print(json.dumps({"experiment": res["experiment"], "configs": len(res["configs"]), "figure": res["figure"]}, indent=2))


if __name__ == "__main__":
    main()
