"""Final 60s Docker pass: exact E1 Linux RSS/FDs/Threads + real hping3 SYN-cookie counters."""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.docker_full_eval import (  # noqa: E402
    RAW_DIR,
    dcomp,
    dexec,
    parse_nstat,
    start_exam_server_in_container,
)


def measure_e1_ps_resources() -> list[dict[str, Any]]:
    print("=== [Final 1] Exact Linux RSS / FDs / Threads at 100..2000 connections ===")
    rows = []
    plan = [
        ("server_threaded.py", [100, 500]),
        ("server_pool.py", [100, 500]),
        ("server_async.py", [100, 500, 1000, 2000]),
    ]
    for script, counts in plan:
        for n in counts:
            extra = ["--pool-size", "64", "--queue-capacity", "1024"] if script == "server_pool.py" else None
            start_exam_server_in_container(
                script,
                flush_policy="group_commit",
                db_path=f"/tmp/ps_{script}_{n}.db",
                extra_args=extra,
            )
            # Open N concurrent connections and keep them alive ~3s via slow autosave
            dexec(
                "clients-lab",
                f"nohup python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients {n // 2} "
                f"--mode persistent --burst-window 0.8 --autosave-interval 2.5 --saves 2 "
                f"--source-ips 172.28.20.10,172.28.20.11,172.28.20.12 --max-concurrency 500 --csv-out /tmp/p1.csv >/dev/null 2>&1 &",
            )
            dexec(
                "clients-hostel",
                f"nohup python -m loadgen.runner --host 172.28.30.2 --port 9000 --clients {n - n // 2} "
                f"--mode persistent --burst-window 0.8 --autosave-interval 2.5 --saves 2 "
                f"--source-ips 172.28.30.10,172.28.30.11,172.28.30.12 --max-concurrency 500 --csv-out /tmp/p2.csv >/dev/null 2>&1 &",
            )
            peak_rss = 0.0
            peak_thr = 0
            peak_fds = 0
            peak_estab = 0
            for _ in range(7):
                time.sleep(0.45)
                out = dexec(
                    "server",
                    f"ps -eo pid,rss,nlwp,args | awk '/python {script}/ && !/awk/ {{print \"PS:\",$1,$2,$3; exit}}'; "
                    f"PID=$(ps -eo pid,args | awk '/python {script}/ && !/awk/ {{print $1; exit}}'); "
                    "if [ -n \"$PID\" ]; then echo \"FDS:$(ls /proc/$PID/fd 2>/dev/null | wc -l)\"; fi; "
                    "ss -s | grep TCP:",
                ).stdout
                for line in out.splitlines():
                    if line.startswith("PS:"):
                        parts = line.split()
                        if len(parts) >= 4:
                            peak_rss = max(peak_rss, round(int(parts[2]) / 1024.0, 2))
                            peak_thr = max(peak_thr, int(parts[3]))
                    elif line.startswith("FDS:"):
                        peak_fds = max(peak_fds, int(line.split(":")[1].strip() or 0))
                    elif line.startswith("TCP:"):
                        m = re.search(r"estab (\d+)", line)
                        if m:
                            peak_estab = max(peak_estab, int(m.group(1)))
            dexec("clients-lab", "pkill -9 -f loadgen.runner || true")
            dexec("clients-hostel", "pkill -9 -f loadgen.runner || true")
            row = {
                "server": script,
                "target_clients": n,
                "peak_estab_sockets": peak_estab,
                "peak_rss_mb": peak_rss,
                "peak_fds": peak_fds,
                "peak_threads": peak_thr,
            }
            rows.append(row)
            print(f"  {script:<18} target={n:<4} estab={peak_estab:<4} rss={peak_rss}MB fds={peak_fds} threads={peak_thr}")
    return rows


def measure_e7_rst_dropped_flood() -> list[dict[str, Any]]:
    print("=== [Final 2] hping3 SYN flood with attacker outbound RST dropped ===")
    dexec("attacker", "iptables -A OUTPUT -p tcp --tcp-flags RST RST -j DROP 2>/dev/null || true")
    rows = []
    for cookies in (0, 1):
        dexec("server", f"rm -f /tmp/e7r_{cookies}.db*")
        start_exam_server_in_container(
            "server_async.py",
            backlog=16,
            somaxconn=16,
            syncookies=cookies,
            db_path=f"/tmp/e7r_{cookies}.db",
        )
        dexec("server", "sysctl -w net.ipv4.tcp_max_syn_backlog=16 >/dev/null 2>&1 || true")
        before = parse_nstat(
            dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows").stdout
        )
        # Target exam-server via router (172.28.50.2) with random spoofed source ports, RST dropped on attacker!
        dexec("attacker", "nohup timeout 5s hping3 -S -p 9000 --flood 172.28.50.2 >/dev/null 2>&1 &")
        time.sleep(1.2)
        ss_synrecv = dexec("server", "ss -s; echo 'SYN_RECV_COUNT:'$(ss -tan state syn-recv | wc -l)").stdout
        legit = dexec(
            "clients-lab",
            "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 40 --mode login_burst --burst-window 1.5 --csv-out /tmp/e7r.csv",
            timeout=30,
        ).stdout
        dexec("attacker", "pkill -9 hping3 || true")
        after = parse_nstat(
            dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows").stdout
        )
        deltas = {k: after.get(k, 0) - before.get(k, 0) for k in after}
        idx = legit.rfind("{")
        ljson = json.loads(legit[idx:]) if idx != -1 else {}
        row = {
            "tcp_syncookies": cookies,
            "legit_completed": ljson.get("completed_clients", 0),
            "legit_total": 40,
            "legit_errors": ljson.get("error_records", 0),
            "nstat_deltas": deltas,
            "ss_during": ss_synrecv.strip(),
        }
        rows.append(row)
        print(f"  syncookies={cookies}: legit={row['legit_completed']}/40 err={row['legit_errors']} deltas={deltas}")
    dexec("attacker", "iptables -D OUTPUT -p tcp --tcp-flags RST RST -j DROP 2>/dev/null || true")
    return rows


def main() -> None:
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(2)
    try:
        e1_rows = measure_e1_ps_resources()
        e7_rows = measure_e7_rst_dropped_flood()
        out = {"e1_live_ps": e1_rows, "e7_syn_flood_rst_dropped": e7_rows}
        (RAW_DIR / "docker_final_metrics.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        print("Saved docker_final_metrics.json successfully.")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
