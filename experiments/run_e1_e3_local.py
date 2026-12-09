"""Member A E1 (V1/V2/V3 Concurrency) & E3 (Deadline Spike) 5-Run CI Runner."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import psutil
from scipy import stats

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from protocol import read_frame, write_frame  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(port: int, timeout_s: float = 8.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Server not ready on port {port}")


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def _mean_ci95(values: list[float]) -> tuple[float, float]:
    n = len(values)
    if n == 0:
        return 0.0, 0.0
    mean = sum(values) / n
    if n == 1:
        return mean, 0.0
    variance = sum((v - mean) ** 2 for v in values) / (n - 1)
    se = math.sqrt(variance / n)
    t_crit = float(stats.t.ppf(0.975, df=n - 1))
    return mean, t_crit * se


class _ResourceMonitor:
    """Samples peak RSS memory (MB), CPU time, and open FDs/handles of server PID."""

    def __init__(self, pid: int, interval_s: float = 0.05) -> None:
        self.proc = psutil.Process(pid)
        self.interval_s = interval_s
        self._stop = threading.Event()
        self.peak_rss_mb = 0.0
        self.peak_fds = 0
        self.cpu_start = 0.0
        self.cpu_end = 0.0
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        try:
            ct = self.proc.cpu_times()
            self.cpu_start = ct.user + ct.system
        except psutil.Error:
            pass
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                rss = self.proc.memory_info().rss / (1024 * 1024)
                if rss > self.peak_rss_mb:
                    self.peak_rss_mb = rss
                fds = (
                    self.proc.num_fds()
                    if hasattr(self.proc, "num_fds")
                    else self.proc.num_handles()
                )
                if fds > self.peak_fds:
                    self.peak_fds = fds
            except psutil.Error:
                break
            self._stop.wait(self.interval_s)

    def stop(self) -> dict[str, float]:
        self._stop.set()
        self._thread.join(timeout=1.0)
        try:
            ct = self.proc.cpu_times()
            self.cpu_end = ct.user + ct.system
        except psutil.Error:
            self.cpu_end = self.cpu_start
        return {
            "peak_rss_mb": round(self.peak_rss_mb, 2),
            "peak_fds": int(self.peak_fds),
            "cpu_time_s": round(max(0.0, self.cpu_end - self.cpu_start), 4),
        }


def _summarize_run(
    latencies_ms: list[float],
    elapsed_s: float,
    ok_count: int,
    err_count: int,
    res_stats: dict[str, float],
) -> dict[str, Any]:
    s = sorted(latencies_ms)
    mean_ms = sum(s) / len(s) if s else 0.0
    return {
        "ok": ok_count,
        "errors": err_count,
        "elapsed_s": round(elapsed_s, 4),
        "throughput_rps": round(ok_count / elapsed_s, 2) if elapsed_s > 0 else 0.0,
        "mean_ms": round(mean_ms, 2),
        "p95_ms": round(_percentile(s, 95), 2),
        "p99_ms": round(_percentile(s, 99), 2),
        **res_stats,
    }


def _client_session(port: int, sid: str, saves: int) -> tuple[list[float], int]:
    lats: list[float] = []
    errs = 0
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=15.0) as sock:
            t0 = time.perf_counter()
            write_frame(sock, {"type": "LOGIN", "seq": 1, "student_id": sid, "exam_id": "E1-E3"})
            r = read_frame(sock)
            lats.append((time.perf_counter() - t0) * 1000.0)
            if not r or not r.get("ok"):
                return lats, errs + 1
            tok = r["token"]

            for q in range(1, saves + 1):
                t0 = time.perf_counter()
                write_frame(
                    sock,
                    {
                        "type": "SAVE",
                        "seq": 1 + q,
                        "token": tok,
                        "question_id": f"Q{q}",
                        "answer": f"ans-{sid}-{q}",
                    },
                )
                sr = read_frame(sock)
                lats.append((time.perf_counter() - t0) * 1000.0)
                if not sr or not sr.get("ok"):
                    errs += 1

            t0 = time.perf_counter()
            write_frame(sock, {"type": "SUBMIT", "seq": 100, "token": tok})
            sub = read_frame(sock)
            lats.append((time.perf_counter() - t0) * 1000.0)
            if not sub or not sub.get("ok"):
                errs += 1
    except OSError:
        errs += 1
    return lats, errs


def run_e1_once(server_script: str, clients: int, saves_per_client: int = 3) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "e1.db"
        port = _free_port()
        cmd = [
            sys.executable,
            str(ROOT / server_script),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--db",
            str(db_path),
            "--flush-policy",
            "group_commit",
            "--max-conns",
            str(max(clients + 100, 2500)),
            "--max-prelogin-per-ip",
            str(max(clients + 100, 2500)),
            "--login-rate-per-ip",
            "5000",
        ]
        if server_script == "server_pool.py":
            cmd.extend(["--pool-size", "32", "--queue-capacity", str(max(clients, 256))])

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            _wait_ready(port)
            mon = _ResourceMonitor(proc.pid)
            mon.start()
            t_start = time.perf_counter()
            all_lats: list[float] = []
            total_errs = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(clients, 128)) as pool:
                futs = [
                    pool.submit(_client_session, port, f"e1-{i}", saves_per_client)
                    for i in range(clients)
                ]
                for f in futs:
                    lats, errs = f.result(timeout=30.0)
                    all_lats.extend(lats)
                    total_errs += errs
            elapsed = time.perf_counter() - t_start
            res_stats = mon.stop()
            ok_ops = max(0, len(all_lats) - total_errs)
            return _summarize_run(all_lats, elapsed, ok_ops, total_errs, res_stats)
        finally:
            proc.terminate()
            proc.wait(timeout=5.0)


def run_e3_once(flush_policy: str, nodelay: bool, submits: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "e3.db"
        port = _free_port()
        cmd = [
            sys.executable,
            str(ROOT / "server_async.py"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--db",
            str(db_path),
            "--flush-policy",
            flush_policy,
            "--max-conns",
            str(max(submits + 100, 2500)),
            "--max-prelogin-per-ip",
            str(max(submits + 100, 2500)),
            "--login-rate-per-ip",
            "5000",
        ]
        if not nodelay:
            cmd.append("--no-nodelay")

        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        conns: list[tuple[socket.socket, str]] = []
        try:
            _wait_ready(port)
            for i in range(submits):
                s = socket.create_connection(("127.0.0.1", port), timeout=10.0)
                if nodelay:
                    s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                write_frame(
                    s, {"type": "LOGIN", "seq": 1, "student_id": f"e3-{i}", "exam_id": "E3"}
                )
                ack = read_frame(s)
                assert ack and ack["ok"]
                conns.append((s, ack["token"]))

            def _submit_one(item: tuple[socket.socket, str]) -> tuple[float, int]:
                s, tok = item
                t0 = time.perf_counter()
                try:
                    write_frame(s, {"type": "SUBMIT", "seq": 2, "token": tok})
                    res = read_frame(s)
                    lat = (time.perf_counter() - t0) * 1000.0
                    return (lat, 0) if (res and res.get("ok")) else (lat, 1)
                except OSError:
                    return (time.perf_counter() - t0) * 1000.0, 1

            mon = _ResourceMonitor(proc.pid)
            mon.start()
            t_start = time.perf_counter()
            lats: list[float] = []
            errs = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(submits, 128)) as pool:
                for lat, err in pool.map(_submit_one, conns):
                    lats.append(lat)
                    errs += err
            elapsed = time.perf_counter() - t_start
            res_stats = mon.stop()
            return _summarize_run(lats, elapsed, submits - errs, errs, res_stats)
        finally:
            for s, _ in conns:
                try:
                    s.close()
                except OSError:
                    pass
            proc.terminate()
            proc.wait(timeout=5.0)


def _aggregate_runs(runs: list[dict[str, Any]], meta: dict[str, Any]) -> dict[str, Any]:
    rps_m, rps_ci = _mean_ci95([r["throughput_rps"] for r in runs])
    lat_m, lat_ci = _mean_ci95([r["mean_ms"] for r in runs])
    p95_m, p95_ci = _mean_ci95([r["p95_ms"] for r in runs])
    p99_m, p99_ci = _mean_ci95([r["p99_ms"] for r in runs])
    rss_m, _ = _mean_ci95([r["peak_rss_mb"] for r in runs])
    fds_m, _ = _mean_ci95([float(r["peak_fds"]) for r in runs])
    cpu_m, _ = _mean_ci95([r["cpu_time_s"] for r in runs])
    return {
        **meta,
        "repeats": len(runs),
        "total_errors": sum(r["errors"] for r in runs),
        "throughput_rps_mean": round(rps_m, 2),
        "throughput_rps_ci95": round(rps_ci, 2),
        "mean_ms_mean": round(lat_m, 2),
        "mean_ms_ci95": round(lat_ci, 2),
        "p95_ms_mean": round(p95_m, 2),
        "p95_ms_ci95": round(p95_ci, 2),
        "p99_ms_mean": round(p99_m, 2),
        "p99_ms_ci95": round(p99_ci, 2),
        "peak_rss_mb_mean": round(rss_m, 2),
        "peak_fds_mean": round(fds_m, 1),
        "cpu_time_s_mean": round(cpu_m, 4),
    }


def _generate_plots(e1_agg: list[dict[str, Any]], e3_agg: list[dict[str, Any]], fig_dir: Path) -> None:
    fig_dir.mkdir(parents=True, exist_ok=True)

    fig, axes = plt.subplots(1, 2, figsize=(11, 4.2))
    labels_map = {
        "server_threaded.py": "V1 Threaded",
        "server_pool.py": "V2 Bounded Pool",
        "server_async.py": "V3 Asyncio",
    }
    for script, label in labels_map.items():
        pts = sorted([r for r in e1_agg if r["server"] == script], key=lambda x: x["clients"])
        if not pts:
            continue
        xs = [p["clients"] for p in pts]
        axes[0].errorbar(
            xs, [p["throughput_rps_mean"] for p in pts],
            yerr=[p["throughput_rps_ci95"] for p in pts], marker="o", capsize=4, label=label,
        )
        axes[1].errorbar(
            xs, [p["p95_ms_mean"] for p in pts],
            yerr=[p["p95_ms_ci95"] for p in pts], marker="o", capsize=4, label=label,
        )

    axes[0].set_title("E1: Throughput vs Concurrent Clients (95% CI)")
    axes[0].set_xlabel("Concurrent Clients")
    axes[0].set_ylabel("Throughput (req/s)")
    axes[0].grid(True, alpha=0.3)
    axes[0].legend()

    axes[1].set_title("E1: p95 Latency vs Concurrent Clients (95% CI)")
    axes[1].set_xlabel("Concurrent Clients")
    axes[1].set_ylabel("p95 Latency (ms)")
    axes[1].grid(True, alpha=0.3)
    axes[1].legend()
    fig.tight_layout()
    fig.savefig(fig_dir / "e1_concurrency.png", dpi=150)
    plt.close(fig)

    fig, axes = plt.subplots(1, 2, figsize=(10, 4.0))
    labels = [f"{r['flush_policy']}\nnodelay={r['tcp_nodelay']}" for r in e3_agg]
    x = list(range(len(labels)))
    axes[0].bar(x, [r["throughput_rps_mean"] for r in e3_agg], yerr=[r["throughput_rps_ci95"] for r in e3_agg], capsize=4)
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(labels, fontsize=8)
    axes[0].set_title("E3: Submit Spike Throughput (95% CI)")
    axes[0].set_ylabel("Throughput (submits/s)")
    axes[0].grid(True, axis="y", alpha=0.3)

    axes[1].bar(x, [r["p95_ms_mean"] for r in e3_agg], yerr=[r["p95_ms_ci95"] for r in e3_agg], capsize=4, color="#d97706")
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(labels, fontsize=8)
    axes[1].set_title("E3: Submit Spike p95 Latency (95% CI)")
    axes[1].set_ylabel("p95 Latency (ms)")
    axes[1].grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(fig_dir / "e3_deadline_spike.png", dpi=150)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run E1 and E3 benchmarks with 95% CI (Member A)")
    parser.add_argument("--e1-clients", type=int, nargs="+", default=[20, 50])
    parser.add_argument("--e3-submits", type=int, default=80)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--out-json", default="data/raw/e1_e3_local.json")
    parser.add_argument("--fig-dir", default="figures")
    args = parser.parse_args()

    e1_agg: list[dict[str, Any]] = []
    print(f"=== E1: Concurrency Comparison ({args.repeats} repeats, 95% t-CI) ===")
    for n in args.e1_clients:
        for script in ("server_threaded.py", "server_pool.py", "server_async.py"):
            runs = [run_e1_once(script, clients=n) for _ in range(args.repeats)]
            agg = _aggregate_runs(runs, {"server": script, "clients": n})
            e1_agg.append(agg)
            print(
                f"  {script:<19} n={n:<4} err={agg['total_errors']:<2} "
                f"rps={agg['throughput_rps_mean']}±{agg['throughput_rps_ci95']} "
                f"p95={agg['p95_ms_mean']}±{agg['p95_ms_ci95']}ms "
                f"rss={agg['peak_rss_mb_mean']}MB fds={agg['peak_fds_mean']} cpu={agg['cpu_time_s_mean']}s"
            )

    e3_agg: list[dict[str, Any]] = []
    print(f"\n=== E3: Deadline Submit Spike ({args.repeats} repeats, 95% t-CI) ===")
    for policy in ("per_save", "group_commit"):
        for nodelay in (True, False):
            runs = [
                run_e3_once(policy, nodelay=nodelay, submits=args.e3_submits)
                for _ in range(args.repeats)
            ]
            agg = _aggregate_runs(
                runs,
                {"flush_policy": policy, "tcp_nodelay": nodelay, "submits": args.e3_submits},
            )
            e3_agg.append(agg)
            print(
                f"  policy={policy:<12} nodelay={str(nodelay):<5} err={agg['total_errors']:<2} "
                f"rps={agg['throughput_rps_mean']}±{agg['throughput_rps_ci95']} "
                f"mean={agg['mean_ms_mean']}±{agg['mean_ms_ci95']}ms "
                f"p95={agg['p95_ms_mean']}±{agg['p95_ms_ci95']}ms"
            )

    out_path = ROOT / args.out_json
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps({"e1": e1_agg, "e3": e3_agg}, indent=2),
        encoding="utf-8",
    )
    _generate_plots(e1_agg, e3_agg, ROOT / args.fig_dir)
    print(f"\nSaved raw summary to {out_path} and plots to {ROOT / args.fig_dir}")


if __name__ == "__main__":
    main()
