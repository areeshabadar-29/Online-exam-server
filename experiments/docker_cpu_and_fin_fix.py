"""Fast fixup script:
1. Measure actual server CPU time (s) & %CPU across 5 repeats at 2,000 clients for V1, V2(256), and V3
   (resolving real Python server PID via `ps -eo pid,args` instead of `pgrep -n`).
2. Verify tcp_fin_timeout=15 vs 60 cleanly at t=22s (with client process sleeping 90s so client never closes first):
   - tcp_fin_timeout=15 -> orphaned FIN-WAIT-2 drops 15 -> 0 by t=22s, while TIME_WAIT persists (60s).
   - tcp_fin_timeout=60 -> orphaned FIN-WAIT-2 stays 15 -> 15 at t=22s.
Merges results cleanly into data/raw/docker_missing_evidence.json.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.docker_full_eval import (  # noqa: E402
    COMPOSE_FILE,
    DOCKER,
    RAW_DIR,
    dcomp,
    dexec,
    start_exam_server_in_container,
)
from experiments.docker_missing_evidence import ci95  # noqa: E402


def _server_pid_and_ticks(script: str) -> tuple[int, float, int]:
    out = dexec(
        "server",
        f"PID=$(ps -eo pid,args | awk '/python {script}/ && !/awk/ {{print $1; exit}}'); "
        "if [ -n \"$PID\" ]; then echo \"$PID\"; cat /proc/$PID/stat 2>/dev/null || true; fi",
    ).stdout.strip()
    t = time.perf_counter()
    lines = out.splitlines()
    if len(lines) >= 2 and lines[0].strip().isdigit() and ")" in lines[1]:
        pid = int(lines[0].strip())
        rest = lines[1].rsplit(")", 1)[1].split()
        if len(rest) >= 13:
            return pid, t, int(rest[11]) + int(rest[12])
    return 0, t, 0


def measure_cpu_2000_5repeats() -> list[dict[str, Any]]:
    print("=== [CPU Fix] E1 2,000-Client Server CPU Time & %CPU (V1, V2-256, V3; 5 repeats) ===")
    models = [
        ("V1 Threaded", "server_threaded.py", ["--max-in-flight", "2048"]),
        ("V2 Pool (256)", "server_pool.py", ["--pool-size", "256", "--queue-capacity", "2048", "--max-in-flight", "2048"]),
        ("V3 Asyncio", "server_async.py", ["--max-in-flight", "2048"]),
    ]
    hz = 100.0
    out = []
    for label, script, extra in models:
        runs = []
        for rep in range(5):
            off = rep * 100
            dexec("server", "rm -f /tmp/cpu2k.db*")
            start_exam_server_in_container(script, db_path="/tmp/cpu2k.db", extra_args=extra)
            pid, t0, tk0 = _server_pid_and_ticks(script)
            specs = [
                ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000 + off),
                ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000 + off),
                ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000 + off),
            ]

            def _run(sp: tuple[str, str, str, str, int, int]) -> dict[str, Any]:
                svc, host, ips, grp, cnt, sv = sp
                txt = dexec(
                    svc,
                    f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                    f"--mode persistent --burst-window 3.0 --autosave-interval 0.0 --saves 2 "
                    f"--group {grp} --seed {sv} --source-ips {ips} --max-concurrency 1200 "
                    f"--csv-out /tmp/cpu2k_{grp}.csv",
                    timeout=90,
                ).stdout
                idx = txt.rfind("{")
                return json.loads(txt[idx:]) if idx != -1 else {}

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                parts = list(pool.map(_run, specs))

            _, t1, tk1 = _server_pid_and_ticks(script)
            wall_s = max(0.001, t1 - t0)
            cpu_s = round(max(0.0, (tk1 - tk0) / hz), 3)
            cpu_pct = round(100.0 * cpu_s / wall_s, 2)
            comp = sum(p.get("completed_clients", 0) for p in parts)
            ok_rec = sum(p.get("ok_records", 0) for p in parts)
            rps = round(ok_rec / wall_s, 2)
            runs.append({"repeat": rep + 1, "pid": pid, "completed": comp, "wall_s": round(wall_s, 3), "cpu_time_s": cpu_s, "cpu_pct": cpu_pct, "rps": rps})
            print(f"    {label:<14} r{rep+1} (pid={pid}): comp={comp}/2000 cpu={cpu_s}s ({cpu_pct}%) wall={wall_s:.2f}s rps={rps}")

        summary = {k: ci95([r[k] for r in runs]) for k in ("completed", "cpu_time_s", "cpu_pct", "rps")}
        out.append({"model": label, "runs": runs, "summary": summary})
        print(f"  => {label:<14} 95% CI: cpu={summary['cpu_time_s']['mean']}±{summary['cpu_time_s']['ci95']}s ({summary['cpu_pct']['mean']}±{summary['cpu_pct']['ci95']}%)")
    return out


def measure_fin_timeout_clean() -> list[dict[str, Any]]:
    print("=== [FIN-WAIT-2 Fix] Actual tcp_fin_timeout=15 vs 60 Verified at t=2s & t=22s ===")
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
            actual_fin = int(dexec("server", "sysctl -n net.ipv4.tcp_fin_timeout").stdout.strip())
            dexec("clients-lab", "pkill -9 -f fin_hold || true")
            # Server opens port 9102, accepts 15 connections, sends 'BYE' and close()s -> orphaned FIN-WAIT-2!
            srv_py = (
                "nohup python -c \""
                "import socket\n"
                "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(('0.0.0.0', 9102)); s.listen(64)\n"
                "for _ in range(15):\n"
                "  c, _ = s.accept(); c.sendall(b'BYE'); c.close()\n"
                "s.close()\n"
                "\" >/dev/null 2>&1 &"
            )
            dexec("server", srv_py)
            time.sleep(0.3)
            # Client keeps 15 sockets alive for 90s without closing -> holds peer in FIN-WAIT-2!
            cli_py = (
                "nohup python -c \""
                "import socket, time\n"
                "# fin_hold marker\n"
                "socks = [socket.create_connection(('172.28.20.2', 9102), timeout=4.0) for _ in range(15)]\n"
                "for k in socks: k.recv(16)\n"
                "time.sleep(90)\n"
                "\" >/dev/null 2>&1 &"
            )
            dexec("clients-lab", cli_py)
            time.sleep(2.0)
            fw2_t2 = int(dexec("server", "ss -tan state fin-wait-2 sport = :9102 | tail -n +2 | wc -l").stdout.strip() or 0)

            # Also check TIME_WAIT on normal client-close connections in parallel to prove 60s 2MSL is unchanged!
            start_exam_server_in_container("server_async.py", db_path="/tmp/fin_check.db")
            dexec("clients-lab", "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 30 --mode login_burst --burst-window 0.3 --csv-out /tmp/fc.csv >/dev/null")
            m_tw2 = re.search(r"timewait (\d+)", dexec("clients-lab", "ss -s").stdout)
            tw_t2 = int(m_tw2.group(1)) if m_tw2 else 0

            time.sleep(20.0)  # t ~ 22s (> tcp_fin_timeout=15, < tcp_fin_timeout=60, < TIME_WAIT=60s)
            fw2_t22 = int(dexec("server", "ss -tan state fin-wait-2 sport = :9102 | tail -n +2 | wc -l").stdout.strip() or 0)
            m_tw22 = re.search(r"timewait (\d+)", dexec("clients-lab", "ss -s").stdout)
            tw_t22 = int(m_tw22.group(1)) if m_tw22 else 0
            dexec("clients-lab", "pkill -9 -f fin_hold || true")
            rows.append({
                "tcp_fin_timeout": actual_fin,
                "fin_wait_2_at_2s": fw2_t2,
                "fin_wait_2_at_22s": fw2_t22,
                "time_wait_at_2s": tw_t2,
                "time_wait_at_22s": tw_t22,
            })
            print(f"  tcp_fin_timeout={actual_fin}: orphaned FIN-WAIT-2 (t=2s -> {fw2_t2}, t=22s -> {fw2_t22}) | TIME_WAIT (t=2s -> {tw_t2}, t=22s -> {tw_t22})")
    finally:
        dexec("clients-lab", "pkill -9 -f fin_hold || true")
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
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(2.0)
    try:
        cpu_res = measure_cpu_2000_5repeats()
        fin_res = measure_fin_timeout_clean()
        path = RAW_DIR / "docker_missing_evidence.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["e1_2000_cpu_only_5repeat_ci"] = cpu_res
        data["e4_tcp_fin_timeout_ab"] = fin_res
        path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        print("Merged clean CPU & tcp_fin_timeout into data/raw/docker_missing_evidence.json")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
