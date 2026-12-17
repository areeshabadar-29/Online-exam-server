"""Targeted Docker Linux fixup captures for E1 resources, E2 SYN retrans pcap,
E4 TIME_WAIT ss -s, E6 ss -ti/ss -o, E7 hping3 syncookies, and E8 ss -tm/pcaps."""

from __future__ import annotations

import json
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
    PCAP_DIR,
    RAW_DIR,
    dcomp,
    dexec,
    parse_nstat,
    run_distributed_load,
    start_exam_server_in_container,
)


def fixup_e1_live_resources() -> list[dict[str, Any]]:
    print("=== [Fixup 1] E1 Live Linux RSS / FDs / Threads at 100..2000 active sockets ===")
    rows = []
    # Open N idle-authenticated connections from clients-lab/hostel/mobile and sample /proc/<pid>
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
                db_path=f"/tmp/res_{script}_{n}.db",
                extra_args=extra,
            )
            # Find exact python PID (not sh -c)
            pid_str = dexec("server", f"pgrep -xo -f 'python {script}' || pgrep -n -f 'python {script}'").stdout.strip()
            pid = int(pid_str) if pid_str.isdigit() else 0

            # Hold n sockets open for 2.5s via loadgen persistent mode with saves=2 and slow autosave
            dexec(
                "clients-lab",
                f"nohup python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients {n // 2} "
                f"--mode persistent --burst-window 1.0 --autosave-interval 1.5 --saves 2 "
                f"--source-ips 172.28.20.10,172.28.20.11,172.28.20.12 --max-concurrency 400 --csv-out /tmp/r1.csv >/dev/null 2>&1 &",
            )
            dexec(
                "clients-hostel",
                f"nohup python -m loadgen.runner --host 172.28.30.2 --port 9000 --clients {n - n // 2} "
                f"--mode persistent --burst-window 1.0 --autosave-interval 1.5 --saves 2 "
                f"--source-ips 172.28.30.10,172.28.30.11,172.28.30.12 --max-concurrency 400 --csv-out /tmp/r2.csv >/dev/null 2>&1 &",
            )
            peak_rss = 0.0
            peak_fds = 0
            peak_thr = 0
            peak_estab = 0
            for _ in range(8):
                time.sleep(0.45)
                out = dexec(
                    "server",
                    f"cat /proc/{pid}/status 2>/dev/null | grep -E 'VmRSS|Threads' || true; "
                    f"echo FDS:$(ls /proc/{pid}/fd 2>/dev/null | wc -l); ss -s | grep TCP:",
                ).stdout
                for line in out.splitlines():
                    if line.startswith("VmRSS:"):
                        m = re.search(r"(\d+)", line)
                        if m:
                            peak_rss = max(peak_rss, round(int(m.group(1)) / 1024.0, 2))
                    elif line.startswith("Threads:"):
                        m = re.search(r"(\d+)", line)
                        if m:
                            peak_thr = max(peak_thr, int(m.group(1)))
                    elif line.startswith("FDS:"):
                        val = int(line.split(":")[1].strip() or 0)
                        peak_fds = max(peak_fds, val)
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


def fixup_e2_syn_retrans_pcap() -> str:
    print("=== [Fixup 2] E2 SYN Retransmission pcap (1s, 3s, 7s backoff) ===")
    start_exam_server_in_container("server_async.py", db_path="/tmp/e2_pcap.db")
    # Packet-buffered (-U) tcpdump on server eth0
    dexec("server", "nohup tcpdump -U -i eth0 -nn -w /results/pcaps/e2_syn_retrans.pcap 'tcp[tcpflags] & tcp-syn != 0' >/tmp/td2.log 2>&1 &")
    time.sleep(0.3)
    # Drop 70% of packets on clients-lab -> router temporarily so multiple SYN attempts retransmit at 1s, 3s, 7s
    dexec("clients-lab", "tc qdisc replace dev eth0 root netem delay 5ms loss 70%")
    dexec(
        "clients-lab",
        "python -c \"import socket\n"
        "for i in range(6):\n"
        "  try:\n"
        "    s=socket.create_connection(('172.28.20.2', 9000), timeout=8.5)\n"
        "    s.close()\n"
        "  except Exception:\n"
        "    pass\n\"",
        timeout=60,
    )
    dexec("clients-lab", "/app/labnet/apply_profiles.sh client lab")
    dexec("server", "pkill -INT tcpdump || true; sleep 0.5")
    trace = dexec("server", "tcpdump -r /results/pcaps/e2_syn_retrans.pcap -nn -tt 2>/dev/null | head -n 45").stdout
    print(trace[:700])
    return trace


def fixup_e4_e6_e8_ss_captures() -> dict[str, Any]:
    print("=== [Fixup 3] E4 TIME_WAIT ss -s, E6 ss -ti/ss -o, E8 ss -tm & tcpdump summaries ===")
    start_exam_server_in_container("server_async.py", db_path="/tmp/e4_live.db")

    # E4: sample ss -s IMMEDIATELY after per_request server_close vs client_close
    dexec("clients-lab", "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 30 --mode per_request --saves 4 --close-mode client --csv-out /tmp/e4c.csv >/dev/null")
    ss_e4_client = dexec("server", "ss -s").stdout
    dexec("clients-lab", "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 30 --mode per_request --saves 4 --close-mode server --csv-out /tmp/e4s.csv >/dev/null")
    ss_e4_server = dexec("server", "ss -s").stdout

    # E6: mobile clients holding connections for 3s so ss -tin and ss -o capture live cwnd/rtt/rto/keepalive
    dexec(
        "clients-mobile",
        "nohup python -m loadgen.runner --host 172.28.40.2 --port 9000 --clients 30 "
        "--mode full_exam --burst-window 0.5 --autosave-interval 0.6 --heartbeat-interval 0.6 --saves 4 "
        "--csv-out /tmp/e6_live.csv >/dev/null 2>&1 &",
    )
    time.sleep(1.4)
    ss_ti = dexec("server", "ss -tin state established | head -n 32").stdout
    ss_o = dexec("server", "ss -o state established | head -n 20").stdout
    ss_tm = dexec("server", "ss -tm state established | head -n 24").stdout
    dexec("clients-mobile", "pkill -9 -f loadgen.runner || true")

    # Summarize E4/E6/E8 pcaps using tcpdump
    e4_head = dexec("server", "tcpdump -r /results/pcaps/e4_time_wait.pcap -nn -tt 'tcp[tcpflags] & tcp-fin != 0' 2>/dev/null | head -n 20").stdout
    e6_head = dexec("server", "tcpdump -r /results/pcaps/e6_mobile_loss.pcap -nn -tt 2>/dev/null | head -n 20").stdout
    e8_on_head = dexec("server", "tcpdump -r /results/pcaps/e8_nodelay_on.pcap -nn -tt 2>/dev/null | head -n 20").stdout
    e8_off_head = dexec("server", "tcpdump -r /results/pcaps/e8_nodelay_off.pcap -nn -tt 2>/dev/null | head -n 20").stdout

    print("  ss -tin sample lines:", len(ss_ti.splitlines()), "ss -tm lines:", len(ss_tm.splitlines()), "ss -o lines:", len(ss_o.splitlines()))
    return {
        "ss_e4_client_close": ss_e4_client.strip(),
        "ss_e4_server_close": ss_e4_server.strip(),
        "ss_ti_mobile": ss_ti.strip(),
        "ss_o_keepalive": ss_o.strip(),
        "ss_tm_buffers": ss_tm.strip(),
        "pcap_e4_fin_head": e4_head.strip(),
        "pcap_e6_head": e6_head.strip(),
        "pcap_e8_nodelay_on_head": e8_on_head.strip(),
        "pcap_e8_nodelay_off_head": e8_off_head.strip(),
    }


def fixup_e7_synflood_counters() -> dict[str, Any]:
    print("=== [Fixup 4] E7 Real hping3 SYN Flood Counter & SYN_RECV Verification ===")
    e7_pcap_head = dexec("server", "tcpdump -r /results/pcaps/e7_syn_flood.pcap -nn -c 15 2>/dev/null").stdout
    print("  Existing e7_syn_flood.pcap preview:\n", e7_pcap_head[:400])

    # Run hping3 directly with small tcp_max_syn_backlog=16 so syncookies=0 overflows SYN queue and syncookies=1 emits cookies!
    out_rows = []
    for cookies in (0, 1):
        dexec("server", f"rm -f /tmp/e7f_{cookies}.db*")
        start_exam_server_in_container("server_async.py", backlog=16, somaxconn=16, syncookies=cookies, db_path=f"/tmp/e7f_{cookies}.db")
        dexec("server", "sysctl -w net.ipv4.tcp_max_syn_backlog=16 >/dev/null 2>&1 || true")
        before = parse_nstat(dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows").stdout)
        # Launch hping3 with spoofed random source IPs inside attack_net so router SNATs / server tracks unique 4-tuples,
        # OR direct flood with --fast/--flood against 172.28.50.2:9000
        dexec("attacker", "nohup timeout 4s hping3 -S -p 9000 -i u100 --rand-source 172.28.50.2 >/dev/null 2>&1 &")
        time.sleep(1.5)
        ss_mid = dexec("server", "ss -s").stdout
        legit = dexec(
            "clients-lab",
            "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 30 --mode login_burst --burst-window 1.5 --csv-out /tmp/e7f_legit.csv",
            timeout=30,
        ).stdout
        dexec("attacker", "pkill -9 hping3 || true")
        after = parse_nstat(dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows").stdout)
        deltas = {k: after.get(k, 0) - before.get(k, 0) for k in after}
        idx = legit.rfind("{")
        ljson = json.loads(legit[idx:]) if idx != -1 else {}
        row = {
            "tcp_syncookies": cookies,
            "legit_completed": ljson.get("completed_clients", 0),
            "legit_errors": ljson.get("error_records", 0),
            "nstat_deltas": deltas,
            "ss_during": ss_mid.strip(),
        }
        out_rows.append(row)
        print(f"  syncookies={cookies}: legit={row['legit_completed']}/30 err={row['legit_errors']} deltas={deltas}")

    return {"existing_pcap_head": e7_pcap_head.strip(), "flood_runs": out_rows}


def main() -> None:
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(2)
    try:
        e1_res = fixup_e1_live_resources()
        e2_trace = fixup_e2_syn_retrans_pcap()
        ss_caps = fixup_e4_e6_e8_ss_captures()
        e7_res = fixup_e7_synflood_counters()
        combined = {
            "e1_live_resources": e1_res,
            "e2_syn_retrans_trace": e2_trace,
            "ss_and_pcap_captures": ss_caps,
            "e7_syn_flood_fixup": e7_res,
        }
        (RAW_DIR / "docker_captures_detail.json").write_text(json.dumps(combined, indent=2), encoding="utf-8")
        print("Saved docker_captures_detail.json successfully.")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
