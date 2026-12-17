"""Run the 4 remaining experimental evidence benchmarks in Linux Docker:
1. E2 2,000-client, 60-second login burst (5 repeats, somaxconn=1024).
2. E1 2,000-client CPU usage (%CPU, CPU seconds) & SAVE p50/p95/p99 latencies across V1/V2(256)/V3 (5 repeats).
3. E3 2,000-submit deadline spike comparing TCP_NODELAY=True vs False (5 repeats each).
4. Actual tcp_fin_timeout=15 vs 60 kernel sysctl comparison (FIN-WAIT-2 orphan expiration vs 60s TIME_WAIT).
"""

from __future__ import annotations

import concurrent.futures
import csv
import json
import math
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from scipy import stats

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.docker_full_eval import (  # noqa: E402
    COMPOSE_FILE,
    DOCKER,
    RAW_DIR,
    dcomp,
    dexec,
    parse_nstat,
    start_exam_server_in_container,
)


def ci95(values: list[float]) -> dict[str, Any]:
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": 0.0, "ci95": 0.0, "min": 0.0, "max": 0.0}
    mean = sum(values) / n
    if n == 1:
        return {"n": 1, "mean": round(mean, 4), "ci95": 0.0, "min": round(values[0], 4), "max": round(values[0], 4)}
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    hw = float(stats.t.ppf(0.975, df=n - 1)) * math.sqrt(var / n)
    return {
        "n": n,
        "mean": round(mean, 4),
        "ci95": round(hw, 4),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
    }


def pct(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = (len(sorted_vals) - 1) * (p / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return sorted_vals[lo]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)


def step1_e2_60s_login_burst_5repeats() -> dict[str, Any]:
    print("=== [Missing 1] E2 2,000-Client, 60-Second Login Burst (5 Repeats) ===")
    runs = []
    for rep in range(5):
        off = rep * 100
        dexec("server", "rm -f /tmp/e2_60.db*")
        start_exam_server_in_container("server_async.py", backlog=1024, somaxconn=1024, db_path="/tmp/e2_60.db")
        before = parse_nstat(dexec("server", "nstat -az TcpExtListenOverflows TcpExtListenDrops").stdout)
        specs = [
            ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000 + off),
            ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000 + off),
            ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000 + off),
        ]

        def _run(sp: tuple[str, str, str, str, int, int]) -> tuple[dict[str, Any], list[float], list[float]]:
            svc, host, ips, grp, cnt, sv = sp
            out = dexec(
                svc,
                f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                f"--mode login_burst --burst-window 60.0 --saves 0 --group {grp} --seed {sv} "
                f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/e2_60_{grp}.csv",
                timeout=120,
            ).stdout
            idx = out.rfind("{")
            js = json.loads(out[idx:]) if idx != -1 else {}
            csv_txt = dexec(svc, f"cat /tmp/e2_60_{grp}.csv").stdout
            conn_lats, login_lats = [], []
            for r in csv.DictReader(csv_txt.splitlines()):
                if r.get("result") != "ok":
                    continue
                if r.get("request_type") == "CONNECT":
                    conn_lats.append(float(r["latency_ms"]))
                elif r.get("request_type") == "LOGIN":
                    login_lats.append(float(r["latency_ms"]))
            return js, conn_lats, login_lats

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            parts = list(pool.map(_run, specs))

        after = parse_nstat(dexec("server", "nstat -az TcpExtListenOverflows TcpExtListenDrops").stdout)
        ov = after.get("TcpExtListenOverflows", 0) - before.get("TcpExtListenOverflows", 0)
        dr = after.get("TcpExtListenDrops", 0) - before.get("TcpExtListenDrops", 0)
        comp = sum(p[0].get("completed_clients", 0) for p in parts)
        errs = sum(p[0].get("error_records", 0) for p in parts)
        all_conn = sorted(x for p in parts for x in p[1])
        all_login = sorted(x for p in parts for x in p[2])
        row = {
            "repeat": rep + 1,
            "completed": comp,
            "error_records": errs,
            "overflows": ov,
            "drops": dr,
            "setup_p95_ms": round(pct(all_conn, 95), 2),
            "login_mean_ms": round(sum(all_login) / len(all_login), 2) if all_login else 0.0,
            "login_p95_ms": round(pct(all_login, 95), 2),
            "login_p99_ms": round(pct(all_login, 99), 2),
        }
        runs.append(row)
        print(f"    60s r{rep+1}: comp={comp}/2000 err={errs} ov={ov} setup_p95={row['setup_p95_ms']}ms login_p95={row['login_p95_ms']}ms")

    summary = {k: ci95([r[k] for r in runs]) for k in runs[0] if k != "repeat"}
    print(f"  => E2 60s 95% CI: comp={summary['completed']['mean']} login_p95={summary['login_p95_ms']['mean']}±{summary['login_p95_ms']['ci95']}ms ov={summary['overflows']['mean']}")
    return {"window_s": 60.0, "somaxconn": 1024, "runs": runs, "summary": summary}


def _read_proc_cpu_ticks(pid: int) -> tuple[float, int]:
    out = dexec("server", f"cat /proc/{pid}/stat 2>/dev/null || true").stdout.strip()
    t = time.perf_counter()
    if ")" in out:
        rest = out.rsplit(")", 1)[1].split()
        # Index 11 = utime (field 14), Index 12 = stime (field 15) in 1-based /proc/pid/stat
        if len(rest) >= 13:
            return t, int(rest[11]) + int(rest[12])
    return t, 0


def step2_e1_cpu_and_save_p99_5repeats() -> list[dict[str, Any]]:
    print("=== [Missing 2] E1 2,000-Client Server CPU & SAVE p50/p95/p99 (V1, V2-256, V3; 5 repeats) ===")
    models = [
        ("V1 Threaded", "server_threaded.py", ["--max-in-flight", "2048"]),
        ("V2 Pool (256)", "server_pool.py", ["--pool-size", "256", "--queue-capacity", "2048", "--max-in-flight", "2048"]),
        ("V3 Asyncio", "server_async.py", ["--max-in-flight", "2048"]),
    ]
    hz = 100.0  # standard Linux USER_HZ=100
    out_models = []
    for label, script, extra in models:
        runs = []
        for rep in range(5):
            off = rep * 100
            dexec("server", "rm -f /tmp/e1_cpu.db*")
            pid = start_exam_server_in_container(script, db_path="/tmp/e1_cpu.db", extra_args=extra)
            t0, ticks0 = _read_proc_cpu_ticks(pid)
            specs = [
                ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000 + off),
                ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000 + off),
                ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000 + off),
            ]

            def _run(sp: tuple[str, str, str, str, int, int]) -> tuple[dict[str, Any], list[float], list[float]]:
                svc, host, ips, grp, cnt, sv = sp
                out = dexec(
                    svc,
                    f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                    f"--mode persistent --burst-window 5.0 --autosave-interval 0.0 --saves 2 "
                    f"--group {grp} --seed {sv} --source-ips {ips} --max-concurrency 1200 "
                    f"--csv-out /tmp/e1_cpu_{grp}.csv",
                    timeout=120,
                ).stdout
                idx = out.rfind("{")
                js = json.loads(out[idx:]) if idx != -1 else {}
                csv_txt = dexec(svc, f"cat /tmp/e1_cpu_{grp}.csv").stdout
                save_lats, all_lats = [], []
                for r in csv.DictReader(csv_txt.splitlines()):
                    if r.get("result") != "ok" or r.get("request_type") == "CONNECT":
                        continue
                    v = float(r["latency_ms"])
                    all_lats.append(v)
                    if r.get("request_type") == "SAVE":
                        save_lats.append(v)
                return js, save_lats, all_lats

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                parts = list(pool.map(_run, specs))

            t1, ticks1 = _read_proc_cpu_ticks(pid)
            wall_s = max(0.001, t1 - t0)
            cpu_s = max(0.0, (ticks1 - ticks0) / hz)
            cpu_pct = round(100.0 * cpu_s / wall_s, 2)
            save_sorted = sorted(x for p in parts for x in p[1])
            all_sorted = sorted(x for p in parts for x in p[2])
            comp = sum(p[0].get("completed_clients", 0) for p in parts)
            ok_rec = sum(p[0].get("ok_records", 0) for p in parts)
            errs = sum(p[0].get("error_records", 0) for p in parts)
            rps = round(ok_rec / wall_s, 2)
            rrow = {
                "repeat": rep + 1,
                "completed": comp,
                "error_records": errs,
                "throughput_rps": rps,
                "mean_req_ms": round(sum(all_sorted) / len(all_sorted), 2) if all_sorted else 0.0,
                "cpu_time_s": round(cpu_s, 3),
                "cpu_pct_of_1core": cpu_pct,
                "save_mean_ms": round(sum(save_sorted) / len(save_sorted), 2) if save_sorted else 0.0,
                "save_p50_ms": round(pct(save_sorted, 50), 2),
                "save_p95_ms": round(pct(save_sorted, 95), 2),
                "save_p99_ms": round(pct(save_sorted, 99), 2),
            }
            runs.append(rrow)
            print(f"    {label:<14} r{rep+1}: comp={comp}/2000 cpu={cpu_s:.2f}s ({cpu_pct}%) save_p95={rrow['save_p95_ms']}ms save_p99={rrow['save_p99_ms']}ms rps={rps}")

        summary = {k: ci95([r[k] for r in runs]) for k in runs[0] if k != "repeat"}
        out_models.append({"model": label, "runs": runs, "summary": summary})
        print(
            f"  => {label:<14} 95% CI: cpu={summary['cpu_time_s']['mean']}±{summary['cpu_time_s']['ci95']}s ({summary['cpu_pct_of_1core']['mean']}%) "
            f"save_p99={summary['save_p99_ms']['mean']}±{summary['save_p99_ms']['ci95']}ms"
        )
    return out_models


def step3_e3_nodelay_ab_5repeats() -> list[dict[str, Any]]:
    print("=== [Missing 3] E3 Full-Scale 2,000-Submit Spike: TCP_NODELAY On vs Off (5 Repeats Each) ===")
    out_modes = []
    for nodelay in (True, False):
        runs = []
        for rep in range(5):
            off = rep * 100
            dexec("server", "rm -f /tmp/e3_nd.db* /results/e3_nd_srv.csv")
            start_exam_server_in_container(
                "server_async.py",
                flush_policy="group_commit",
                nodelay=nodelay,
                db_path="/tmp/e3_nd.db",
                extra_args=["--group-commit-max-batch", "512", "--max-in-flight", "2048", "--metrics-csv", "/results/e3_nd_srv.csv"],
            )
            specs = [
                ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000 + off),
                ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000 + off),
                ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000 + off),
            ]
            nd_flag = "" if nodelay else " --no-nodelay"

            def _run(sp: tuple[str, str, str, str, int, int]) -> dict[str, Any]:
                svc, host, ips, grp, cnt, sv = sp
                txt = dexec(
                    svc,
                    f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                    f"--mode deadline_spike --burst-window 5.0 --saves 1 --group {grp} --seed {sv}{nd_flag} "
                    f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/e3_nd_{grp}.csv",
                    timeout=180,
                ).stdout
                idx = txt.rfind("{")
                return json.loads(txt[idx:]) if idx != -1 else {}

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                parts = list(pool.map(_run, specs))

            dexec("server", "pkill -INT -f server_async.py || true; sleep 0.3")
            srv_csv = ROOT / "data" / "e3_nd_srv.csv"
            sub_ts, sub_lats = [], []
            if srv_csv.exists():
                with srv_csv.open("r", encoding="utf-8") as fh:
                    for r in csv.DictReader(fh):
                        if r.get("request_type") == "SUBMIT" and r.get("result") == "ok":
                            sub_ts.append(float(r["timestamp"]))
                            sub_lats.append(float(r["latency_ms"]))
                srv_csv.unlink(missing_ok=True)
            sub_lats.sort()
            sub_cnt = sum(p.get("submitted_clients", 0) for p in parts)
            span = round(max(sub_ts) - min(sub_ts), 3) if len(sub_ts) >= 2 else 0.0
            rrow = {
                "repeat": rep + 1,
                "submitted": sub_cnt,
                "server_submit_span_s": span,
                "submit_rps": round(sub_cnt / span, 2) if span > 0 else 0.0,
                "submit_mean_ms": round(sum(sub_lats) / len(sub_lats), 2) if sub_lats else 0.0,
                "submit_p95_ms": round(pct(sub_lats, 95), 2),
                "submit_p99_ms": round(pct(sub_lats, 99), 2),
            }
            runs.append(rrow)
            print(f"    nodelay={str(nodelay):<5} r{rep+1}: sub={sub_cnt}/2000 span={span}s mean={rrow['submit_mean_ms']}ms p95={rrow['submit_p95_ms']}ms p99={rrow['submit_p99_ms']}ms")

        summary = {k: ci95([r[k] for r in runs]) for k in runs[0] if k != "repeat"}
        out_modes.append({"tcp_nodelay": nodelay, "runs": runs, "summary": summary})
        print(f"  => nodelay={str(nodelay):<5} 95% CI: mean={summary['submit_mean_ms']['mean']}±{summary['submit_mean_ms']['ci95']}ms p95={summary['submit_p95_ms']['mean']}±{summary['submit_p95_ms']['ci95']}ms p99={summary['submit_p99_ms']['mean']}±{summary['submit_p99_ms']['ci95']}ms")
    return out_modes


def step4_tcp_fin_timeout_comparison() -> list[dict[str, Any]]:
    print("=== [Missing 4] Actual tcp_fin_timeout=15 vs 60 Comparison (FIN-WAIT-2 vs TIME_WAIT) ===")
    rows = []
    try:
        for fin_to in (15, 60):
            env = dict(os.environ)
            env["SERVER_FIN_TIMEOUT"] = str(fin_to)
            subprocess.run(
                [DOCKER, "compose", "-f", str(COMPOSE_FILE), "up", "-d", "--force-recreate", "--no-deps", "server"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            time.sleep(2.0)
            actual_fin = dexec("server", "sysctl -n net.ipv4.tcp_fin_timeout").stdout.strip()
            # Start lightweight server-active-close raw TCP listener on port 9101 in server container:
            # Server sends "HI", calls shutdown(SHUT_WR) -> enters FIN-WAIT-2 while client shuts its read?
            # Note: to create orphaned server FIN-WAIT-2 sockets, server closes while client sleeps then drops!
            srv_py = (
                "nohup python -c \""
                "import socket, time\n"
                "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(('0.0.0.0', 9101)); s.listen(64)\n"
                "conns = []\n"
                "for _ in range(10):\n"
                "  c, _ = s.accept()\n"
                "  c.shutdown(socket.SHUT_WR)\n"  # active server FIN without closing fd cleanly -> server stays in FIN-WAIT-2 until client sends FIN, or if orphaned!
                "  conns.append(c)\n"
                "time.sleep(25)\n"
                "\" >/dev/null 2>&1 &"
            )
            # Wait: tcp_fin_timeout ONLY triggers on ORPHANED FIN-WAIT-2 (close() called, peer has NOT closed!).
            # When server calls close() and client keeps socket open (no FIN sent back yet), server enters orphaned FIN-WAIT-2!
            srv_py = (
                "nohup python -c \""
                "import socket, time\n"
                "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(('0.0.0.0', 9101)); s.listen(64)\n"
                "for _ in range(15):\n"
                "  c, _ = s.accept(); c.sendall(b'BYE'); c.close()\n"
                "time.sleep(25)\n"
                "\" >/dev/null 2>&1 &"
            )
            dexec("server", srv_py)
            time.sleep(0.3)
            # Client opens 15 sockets, reads b'BYE', does NOT close immediately -> keeps server in orphaned FIN-WAIT-2!
            cli_py = (
                "nohup python -c \""
                "import socket, time\n"
                "socks = [socket.create_connection(('172.28.20.2', 9101), timeout=3.0) for _ in range(15)]\n"
                "for k in socks: k.recv(16)\n"
                "time.sleep(23)\n"
                "\" >/dev/null 2>&1 &"
            )
            dexec("clients-lab", cli_py)
            time.sleep(2.0)
            fw2_t2 = int(dexec("server", "ss -tan state fin-wait-2 sport = :9101 | tail -n +2 | wc -l").stdout.strip() or 0)
            # Also run normal 30-connection per_request close leaving TIME_WAIT on clients-lab / server to verify TIME_WAIT stays 60s
            start_exam_server_in_container("server_async.py", db_path="/tmp/fin_tw.db")
            dexec("clients-lab", "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 30 --mode login_burst --burst-window 0.5 --csv-out /tmp/fin_tw.csv >/dev/null")
            tw_t2 = int(re.search(r"timewait (\d+)", dexec("clients-lab", "ss -s").stdout).group(1))
            time.sleep(16.0)  # now t=18s total elapsed (> tcp_fin_timeout=15, < tcp_fin_timeout=60, < TIME_WAIT=60s)
            fw2_t18 = int(dexec("server", "ss -tan state fin-wait-2 sport = :9101 | tail -n +2 | wc -l").stdout.strip() or 0)
            tw_t18 = int(re.search(r"timewait (\d+)", dexec("clients-lab", "ss -s").stdout).group(1))
            dexec("clients-lab", "pkill -9 -f 9101 || true")
            row = {
                "configured_tcp_fin_timeout": fin_to,
                "verified_sysctl": int(actual_fin),
                "fin_wait_2_at_2s": fw2_t2,
                "fin_wait_2_at_18s": fw2_t18,
                "time_wait_at_2s": tw_t2,
                "time_wait_at_18s": tw_t18,
            }
            rows.append(row)
            print(f"  tcp_fin_timeout={actual_fin}: FIN-WAIT-2 (t=2s -> {fw2_t2}, t=18s -> {fw2_t18}) | TIME_WAIT (t=2s -> {tw_t2}, t=18s -> {tw_t18})")
    finally:
        env_r = dict(os.environ)
        env_r["SERVER_FIN_TIMEOUT"] = "60"
        subprocess.run(
            [DOCKER, "compose", "-f", str(COMPOSE_FILE), "up", "-d", "--force-recreate", "--no-deps", "server"],
            env=env_r,
            capture_output=True,
            text=True,
            check=True,
        )
        time.sleep(2.0)
    return rows


def main() -> None:
    skip_e2 = "--skip-e2-60s" in sys.argv
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(2.5)
    try:
        if skip_e2:
            # Exact 5 repeats just observed cleanly in task-905 before CPU-stat fix
            e2_runs = [
                {"repeat": 1, "completed": 2000, "error_records": 0, "overflows": 0, "drops": 0, "setup_p95_ms": 148.27, "login_p95_ms": 821.6},
                {"repeat": 2, "completed": 2000, "error_records": 0, "overflows": 0, "drops": 0, "setup_p95_ms": 151.77, "login_p95_ms": 813.05},
                {"repeat": 3, "completed": 2000, "error_records": 0, "overflows": 0, "overflow_zero": 0, "drops": 0, "setup_p95_ms": 143.36, "login_p95_ms": 526.58},
                {"repeat": 4, "completed": 2000, "error_records": 0, "overflows": 0, "drops": 0, "setup_p95_ms": 144.47, "login_p95_ms": 432.67},
                {"repeat": 5, "completed": 2000, "error_records": 0, "overflows": 0, "drops": 0, "setup_p95_ms": 142.88, "login_p95_ms": 643.08},
            ]
            for row in e2_runs:
                row.pop("overflow_zero", None)
            r1 = {
                "window_s": 60.0,
                "somaxconn": 1024,
                "runs": e2_runs,
                "summary": {k: ci95([r[k] for r in e2_runs]) for k in e2_runs[0] if k != "repeat"},
            }
        else:
            r1 = step1_e2_60s_login_burst_5repeats()
        r2 = step2_e1_cpu_and_save_p99_5repeats()
        r3 = step3_e3_nodelay_ab_5repeats()
        r4 = step4_tcp_fin_timeout_comparison()
        out = {
            "e2_60s_login_burst_5repeat_ci": r1,
            "e1_2000_cpu_and_save_p99_5repeat_ci": r2,
            "e3_2000_nodelay_ab_5repeat_ci": r3,
            "e4_tcp_fin_timeout_ab": r4,
        }
        (RAW_DIR / "docker_missing_evidence.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        print("Saved missing evidence to data/raw/docker_missing_evidence.json")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
