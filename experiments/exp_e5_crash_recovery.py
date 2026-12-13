"""Member A E5 Experiment: 5-Repeat Disconnects, Server Crash, and Reconnection Storm."""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import random
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.process_results import mean_ci95, percentile  # noqa: E402
from experiments.record_settings import append_settings  # noqa: E402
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
            time.sleep(0.02)
    raise TimeoutError(f"Server not ready on port {port}")


def run_e5_once(
    *,
    flush_policy: str,
    clients: int,
    saves_per_client: int,
    disconnect_rate: float,
    seed: int,
) -> dict[str, Any]:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / f"e5_{flush_policy}_{seed}.db"
        port1 = _free_port()
        cmd1 = [
            sys.executable,
            str(ROOT / "server_async.py"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port1),
            "--db",
            str(db_path),
            "--flush-policy",
            flush_policy,
            "--max-conns",
            str(max(clients + 100, 2500)),
            "--max-prelogin-per-ip",
            str(max(clients + 100, 2500)),
            "--login-rate-per-ip",
            "5000",
        ]
        proc1 = subprocess.Popen(cmd1, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        acked: dict[str, tuple[str, dict[str, int]]] = {}
        mid_exam_resumes = 0

        try:
            _wait_ready(port1)
            for c in range(clients):
                sid = f"e5-{seed}-{c}"
                saved_seqs: dict[str, int] = {}
                sock = socket.create_connection(("127.0.0.1", port1), timeout=10.0)
                try:
                    write_frame(
                        sock,
                        {
                            "type": "LOGIN",
                            "seq": 1,
                            "student_id": sid,
                            "exam_id": "CSC340-E5",
                            "client_group": "mobile" if c % 5 == 0 else "lab",
                        },
                    )
                    l_ack = read_frame(sock)
                    assert l_ack and l_ack["ok"], f"LOGIN failed: {l_ack}"
                    tok = l_ack["token"]

                    for q in range(1, saves_per_client + 1):
                        if rng.random() < disconnect_rate:
                            sock.close()
                            # Exponential backoff with jitter before RESUME
                            time.sleep(rng.uniform(0.005, 0.025))
                            sock = socket.create_connection(("127.0.0.1", port1), timeout=10.0)
                            write_frame(sock, {"type": "RESUME", "seq": 50 + q, "token": tok})
                            res_ack = read_frame(sock)
                            assert res_ack and res_ack["ok"]
                            assert set(res_ack["saved_questions"].keys()) == set(saved_seqs.keys())
                            mid_exam_resumes += 1

                        qid = f"Q{q}"
                        seq = 1 + q
                        write_frame(
                            sock,
                            {
                                "type": "SAVE",
                                "seq": seq,
                                "token": tok,
                                "question_id": qid,
                                "answer": f"ans-{sid}-{qid}",
                            },
                        )
                        s_ack = read_frame(sock)
                        assert s_ack and s_ack["ok"], f"SAVE failed: {s_ack}"
                        saved_seqs[qid] = seq
                    acked[sid] = (tok, saved_seqs)
                finally:
                    sock.close()
        finally:
            crash_t0 = time.perf_counter()
            proc1.kill()
            proc1.wait(timeout=5.0)

        port2 = _free_port()
        cmd2 = [
            sys.executable,
            str(ROOT / "server_async.py"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port2),
            "--db",
            str(db_path),
            "--flush-policy",
            flush_policy,
            "--max-conns",
            str(max(clients + 100, 2500)),
            "--max-prelogin-per-ip",
            str(max(clients + 100, 2500)),
            "--login-rate-per-ip",
            "5000",
        ]
        proc2 = subprocess.Popen(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        resume_lats_ms: list[float] = []
        lost_answers = 0
        idempotency_violations = 0

        try:
            _wait_ready(port2)
            recovery_ms = (time.perf_counter() - crash_t0) * 1000.0

            def _storm_client(item: tuple[str, tuple[str, dict[str, int]]]) -> tuple[float, int, int]:
                sid, (tok, expected_seqs) = item
                t0 = time.perf_counter()
                missing = 0
                dup_err = 0
                with socket.create_connection(("127.0.0.1", port2), timeout=10.0) as sock:
                    write_frame(sock, {"type": "RESUME", "seq": 100, "token": tok})
                    r_ack = read_frame(sock)
                    lat_ms = (time.perf_counter() - t0) * 1000.0
                    if not r_ack or not r_ack.get("ok"):
                        return lat_ms, len(expected_seqs), 1
                    recovered = set(r_ack["saved_questions"].keys())
                    missing = len(set(expected_seqs.keys()) - recovered)

                    # Replay Q1 with identical seq to verify post-crash idempotency.
                    write_frame(
                        sock,
                        {
                            "type": "SAVE",
                            "seq": expected_seqs["Q1"],
                            "token": tok,
                            "question_id": "Q1",
                            "answer": f"ans-{sid}-Q1",
                        },
                    )
                    dup_ack = read_frame(sock)
                    if not dup_ack or not dup_ack.get("ok") or not dup_ack.get("duplicate"):
                        dup_err += 1

                    write_frame(sock, {"type": "SUBMIT", "seq": 101, "token": tok})
                    sub_ack = read_frame(sock)
                    if not sub_ack or not sub_ack.get("ok"):
                        dup_err += 1
                return lat_ms, missing, dup_err

            storm_t0 = time.perf_counter()
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(clients, 64)) as pool:
                for lat_ms, missing, dup_err in pool.map(_storm_client, acked.items()):
                    resume_lats_ms.append(lat_ms)
                    lost_answers += missing
                    idempotency_violations += dup_err
            storm_ms = (time.perf_counter() - storm_t0) * 1000.0
        finally:
            proc2.terminate()
            proc2.wait(timeout=5.0)

        # Verify exact SQLite row count matches expected unique saves (0 duplicate rows).
        conn = sqlite3.connect(str(db_path))
        try:
            row_count = int(conn.execute("SELECT COUNT(*) FROM answers").fetchone()[0])
        finally:
            conn.close()

        expected_total = clients * saves_per_client
        duplicate_rows = max(0, row_count - expected_total)
        return {
            "seed": seed,
            "flush_policy": flush_policy,
            "acked_answers": expected_total,
            "db_rows": row_count,
            "lost_answers": lost_answers,
            "duplicate_answers": duplicate_rows + idempotency_violations,
            "mid_exam_resumes": mid_exam_resumes,
            "recovery_time_ms": round(recovery_ms, 2),
            "storm_duration_ms": round(storm_ms, 2),
            "resume_mean_ms": round(sum(resume_lats_ms) / len(resume_lats_ms), 2),
            "resume_p95_ms": round(percentile(resume_lats_ms, 95), 2),
        }


def _aggregate(runs: list[dict[str, Any]], policy: str) -> dict[str, Any]:
    rec_m, rec_ci, _, _ = mean_ci95([r["recovery_time_ms"] for r in runs])
    storm_m, storm_ci, _, _ = mean_ci95([r["storm_duration_ms"] for r in runs])
    res_m, res_ci, _, _ = mean_ci95([r["resume_mean_ms"] for r in runs])
    p95_m, p95_ci, _, _ = mean_ci95([r["resume_p95_ms"] for r in runs])
    return {
        "flush_policy": policy,
        "repeats": len(runs),
        "total_acked": sum(r["acked_answers"] for r in runs),
        "total_lost": sum(r["lost_answers"] for r in runs),
        "total_duplicates": sum(r["duplicate_answers"] for r in runs),
        "total_mid_exam_resumes": sum(r["mid_exam_resumes"] for r in runs),
        "recovery_time_ms_mean": round(rec_m, 2),
        "recovery_time_ms_ci95": round(rec_ci, 2),
        "storm_duration_ms_mean": round(storm_m, 2),
        "storm_duration_ms_ci95": round(storm_ci, 2),
        "resume_mean_ms_mean": round(res_m, 2),
        "resume_mean_ms_ci95": round(res_ci, 2),
        "resume_p95_ms_mean": round(p95_m, 2),
        "resume_p95_ms_ci95": round(p95_ci, 2),
        "runs": runs,
    }


def _plot_e5(summaries: list[dict[str, Any]], out_path: Path) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, axes = plt.subplots(1, 2, figsize=(10, 4.0))
    labels = [s["flush_policy"] for s in summaries]
    x = list(range(len(labels)))

    axes[0].bar(
        x,
        [s["recovery_time_ms_mean"] for s in summaries],
        yerr=[s["recovery_time_ms_ci95"] for s in summaries],
        capsize=5,
        color=["#2563eb", "#059669"],
    )
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(labels)
    axes[0].set_title("E5: Server Restart Recovery Time (95% CI)")
    axes[0].set_ylabel("Recovery Time (ms)")
    axes[0].grid(True, axis="y", alpha=0.3)

    axes[1].bar(
        x,
        [s["resume_p95_ms_mean"] for s in summaries],
        yerr=[s["resume_p95_ms_ci95"] for s in summaries],
        capsize=5,
        color=["#d97706", "#0d9488"],
    )
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(labels)
    axes[1].set_title("E5: Reconnection Storm RESUME p95 (95% CI)")
    axes[1].set_ylabel("RESUME p95 Latency (ms)")
    axes[1].grid(True, axis="y", alpha=0.3)

    fig.suptitle("E5 Crash Recovery & Reconnection Storm (0 Lost, 0 Duplicate Answers)")
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run 5-repeat E5 crash-recovery experiment (Member A)")
    parser.add_argument("--clients", type=int, default=30)
    parser.add_argument("--saves", type=int, default=4)
    parser.add_argument("--disconnect-rate", type=float, default=0.05)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--base-seed", type=int, default=601)
    parser.add_argument("--out-json", default="data/raw/e5_summary.json")
    parser.add_argument("--fig-path", default="figures/e5_crash_recovery.png")
    args = parser.parse_args()

    append_settings(tag="e5_crash_recovery")
    summaries: list[dict[str, Any]] = []
    print(f"=== E5: Disconnects + Kill/Restart + Reconnection Storm ({args.repeats} repeats) ===")
    for policy in ("per_save", "group_commit"):
        runs = [
            run_e5_once(
                flush_policy=policy,
                clients=args.clients,
                saves_per_client=args.saves,
                disconnect_rate=args.disconnect_rate,
                seed=args.base_seed + i,
            )
            for i in range(args.repeats)
        ]
        agg = _aggregate(runs, policy)
        summaries.append(agg)
        assert agg["total_lost"] == 0, f"Lost answers detected in {policy}: {agg['total_lost']}"
        assert agg["total_duplicates"] == 0, f"Duplicate answers detected in {policy}: {agg['total_duplicates']}"
        print(
            f"  policy={policy:<12} acked={agg['total_acked']} lost={agg['total_lost']} "
            f"dups={agg['total_duplicates']} mid_resumes={agg['total_mid_exam_resumes']} "
            f"recovery={agg['recovery_time_ms_mean']}±{agg['recovery_time_ms_ci95']}ms "
            f"storm={agg['storm_duration_ms_mean']}±{agg['storm_duration_ms_ci95']}ms "
            f"resume_p95={agg['resume_p95_ms_mean']}±{agg['resume_p95_ms_ci95']}ms"
        )

    out_json = ROOT / args.out_json
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps({"e5": summaries}, indent=2), encoding="utf-8")
    _plot_e5(summaries, ROOT / args.fig_path)
    print(f"Saved E5 summary to {out_json} and plot to {ROOT / args.fig_path}")


if __name__ == "__main__":
    main()
