"""Member A E1 (V1/V2/V3 Concurrency Comparison) and E3 (Deadline Submit Spike) Runner."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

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


def _summarize_latencies(latencies_ms: list[float], elapsed_s: float, ok_count: int, err_count: int) -> dict[str, Any]:
    s = sorted(latencies_ms)
    mean_ms = sum(s) / len(s) if s else 0.0
    return {
        "ok": ok_count,
        "errors": err_count,
        "elapsed_s": round(elapsed_s, 3),
        "throughput_rps": round(ok_count / elapsed_s, 2) if elapsed_s > 0 else 0.0,
        "mean_ms": round(mean_ms, 2),
        "p95_ms": round(_percentile(s, 95), 2),
        "p99_ms": round(_percentile(s, 99), 2),
    }


def _client_session(port: int, sid: str, saves: int) -> tuple[list[float], int]:
    lats: list[float] = []
    errs = 0
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=10.0) as sock:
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


def run_e1_case(server_script: str, clients: int, saves_per_client: int = 3) -> dict[str, Any]:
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
            ok_ops = len(all_lats) - total_errs
            summary = _summarize_latencies(all_lats, elapsed, max(0, ok_ops), total_errs)
            summary["server"] = server_script
            summary["clients"] = clients
            return summary
        finally:
            proc.terminate()
            proc.wait(timeout=5.0)


def run_e3_case(flush_policy: str, nodelay: bool, submits: int) -> dict[str, Any]:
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
            # Pre-login all clients before firing the deadline submit spike.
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
                    if res and res.get("ok"):
                        return lat, 0
                    return lat, 1
                except OSError:
                    return (time.perf_counter() - t0) * 1000.0, 1

            t_start = time.perf_counter()
            lats: list[float] = []
            errs = 0
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(submits, 128)) as pool:
                for lat, err in pool.map(_submit_one, conns):
                    lats.append(lat)
                    errs += err
            elapsed = time.perf_counter() - t_start
            summary = _summarize_latencies(lats, elapsed, submits - errs, errs)
            summary["flush_policy"] = flush_policy
            summary["tcp_nodelay"] = nodelay
            summary["submits"] = submits
            return summary
        finally:
            for s, _ in conns:
                try:
                    s.close()
                except OSError:
                    pass
            proc.terminate()
            proc.wait(timeout=5.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run local E1 and E3 benchmarks (Member A)")
    parser.add_argument("--e1-clients", type=int, nargs="+", default=[25, 60])
    parser.add_argument("--e3-submits", type=int, default=100)
    parser.add_argument("--out-json", default=None, help="Optional JSON summary output path")
    args = parser.parse_args()

    e1_results = []
    print("=== E1: Concurrency Model Comparison (V1 vs V2 vs V3) ===")
    for n in args.e1_clients:
        for script in ("server_threaded.py", "server_pool.py", "server_async.py"):
            res = run_e1_case(script, clients=n)
            e1_results.append(res)
            print(
                f"  {script:<19} clients={n:<4} ok={res['ok']:<4} err={res['errors']:<3} "
                f"rps={res['throughput_rps']:<8} mean={res['mean_ms']}ms p95={res['p95_ms']}ms p99={res['p99_ms']}ms"
            )

    e3_results = []
    print("\n=== E3: Deadline Submit Spike (Flush Policy x TCP_NODELAY) ===")
    for policy in ("per_save", "group_commit"):
        for nodelay in (True, False):
            res = run_e3_case(policy, nodelay=nodelay, submits=args.e3_submits)
            e3_results.append(res)
            print(
                f"  policy={policy:<12} nodelay={str(nodelay):<5} submits={args.e3_submits} "
                f"err={res['errors']:<3} rps={res['throughput_rps']:<8} "
                f"mean={res['mean_ms']}ms p95={res['p95_ms']}ms p99={res['p99_ms']}ms"
            )

    if args.out_json:
        out_path = Path(args.out_json)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps({"e1": e1_results, "e3": e3_results}, indent=2),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
