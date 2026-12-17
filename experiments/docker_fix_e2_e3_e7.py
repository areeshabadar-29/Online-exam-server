"""Targeted 60s Docker fixup for:
1. E2 longer 1s/3s/7s SYN retransmission pcap (drop SYN-ACK at router so server sees all retries).
2. E3 per_save with --max-write-queue 32 (< 64 executor workers) so overload emits fast BUSY instead of TimeoutError.
3. E7 verify whether container net.ipv4.tcp_syncookies can be set to 0 via SERVER_SYNCOOKIES=0 vs forced=1, and explain legit error codes.
"""

from __future__ import annotations

import concurrent.futures
import csv
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments.docker_full_eval import (  # noqa: E402
    DOCKER,
    COMPOSE_FILE,
    RAW_DIR,
    dcomp,
    dexec,
    parse_nstat,
    start_exam_server_in_container,
)


def fix_e3_per_save_fast_busy() -> dict[str, Any]:
    print("=== [Fix 1] E3 per_save 2,000 submits with --max-write-queue 24 (fast BUSY backpressure) ===")
    dexec("server", "rm -f /tmp/e3_ps_busy.db* /results/e3_ps_srv.csv")
    start_exam_server_in_container(
        "server_async.py",
        flush_policy="per_save",
        db_path="/tmp/e3_ps_busy.db",
        extra_args=[
            "--max-write-queue", "24",
            "--max-in-flight", "64",
            "--metrics-csv", "/results/e3_ps_srv.csv",
        ],
    )
    specs = [
        ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000),
        ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000),
        ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000),
    ]

    def _run(sp: tuple[str, str, str, str, int, int]) -> tuple[dict[str, Any], Counter[str]]:
        svc, host, ips, grp, cnt, seed_val = sp
        out = dexec(
            svc,
            f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
            f"--mode deadline_spike --burst-window 5.0 --saves 1 --group {grp} --seed {seed_val} "
            f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/e3_psb_{grp}.csv",
            timeout=240,
        ).stdout
        idx = out.rfind("{")
        js = json.loads(out[idx:]) if idx != -1 else {}
        ec: Counter[str] = Counter()
        csv_txt = dexec(svc, f"cat /tmp/e3_psb_{grp}.csv 2>/dev/null || true").stdout
        for r in csv.DictReader(csv_txt.splitlines()):
            if r.get("result") != "ok":
                ec[r.get("error_code") or "UNKNOWN"] += 1
        return js, ec

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        parts = list(pool.map(_run, specs))

    dexec("server", "pkill -INT -f server_async.py || true; sleep 0.4")
    srv_csv = ROOT / "data" / "e3_ps_srv.csv"
    sub_ok_ts: list[float] = []
    sub_lats: list[float] = []
    if srv_csv.exists():
        with srv_csv.open("r", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                if r.get("request_type") == "SUBMIT" and r.get("result") == "ok":
                    sub_ok_ts.append(float(r["timestamp"]))
                    sub_lats.append(float(r["latency_ms"]))
        srv_csv.unlink(missing_ok=True)

    tot_err: Counter[str] = Counter()
    for _, ec in parts:
        tot_err.update(ec)
    submitted = sum(p[0].get("submitted_clients", 0) for p in parts)
    span = round(max(sub_ok_ts) - min(sub_ok_ts), 3) if len(sub_ok_ts) >= 2 else 0.0
    max_spike = round(max((p[0].get("spike_elapsed_s", 0.0) for p in parts), default=0.0), 3)
    sub_lats.sort()
    p95 = round(sub_lats[int(0.95 * (len(sub_lats) - 1))], 2) if sub_lats else 0.0
    res = {
        "config": "per_save_bounded_q24_in_flight64_2000",
        "flush_policy": "per_save",
        "clients": 2000,
        "submitted_clients": submitted,
        "server_submit_span_s": span,
        "max_client_spike_elapsed_s": max_spike,
        "submit_rps": round(submitted / span, 2) if span > 0 else 0.0,
        "submit_p95_ms": p95,
        "error_records": sum(p[0].get("error_records", 0) for p in parts),
        "error_breakdown": dict(tot_err),
    }
    print(f"  per_save_q24: sub={submitted}/2000 span={span}s client_spike={max_spike}s p95={p95}ms err={dict(tot_err)}")
    return res


def fix_e2_1_3_7_syn_pcap() -> dict[str, Any]:
    print("=== [Fix 2] E2 Longer 1s/3s/7s SYN Retransmission Pcap (dropping SYN-ACK on router) ===")
    start_exam_server_in_container("server_async.py", db_path="/tmp/e2_syn_retry.db")
    # Drop SYN-ACKs returning to clients-lab on router FORWARD chain for 8.5 s -> client retries at +1s, +3s, +7s, then allow!
    dexec("server", "nohup tcpdump -i eth0 -nn -w /results/pcaps/e2_syn_retrans.pcap 'tcp[tcpflags] & tcp-syn != 0' >/dev/null 2>&1 &")
    dexec("router", "iptables -I FORWARD -s 172.28.10.10 -d 172.28.20.0/24 -p tcp --tcp-flags SYN,ACK SYN,ACK -j DROP", check=True)
    time.sleep(0.2)
    # Schedule router rule removal after 8.5s in background while clients connect with 16s timeout!
    dexec("router", "nohup sh -c 'sleep 8.5; iptables -D FORWARD -s 172.28.10.10 -d 172.28.20.0/24 -p tcp --tcp-flags SYN,ACK SYN,ACK -j DROP 2>/dev/null || true' >/dev/null 2>&1 &")
    dexec(
        "clients-lab",
        "python -c \"import concurrent.futures, socket\n"
        "def c(i):\n"
        "  try:\n"
        "    with socket.create_connection(('172.28.20.2', 9000), timeout=16.0): pass\n"
        "  except Exception: pass\n"
        "with concurrent.futures.ThreadPoolExecutor(max_workers=20) as p:\n"
        "  list(p.map(c, range(20)))\n"
        "\"",
        timeout=30,
    )
    dexec("router", "iptables -D FORWARD -s 172.28.10.10 -d 172.28.20.0/24 -p tcp --tcp-flags SYN,ACK SYN,ACK -j DROP 2>/dev/null || true")
    dexec("server", "pkill -INT tcpdump || true; sleep 0.4")

    txt = dexec("server", "tcpdump -r /results/pcaps/e2_syn_retrans.pcap -nn -tt 2>/dev/null").stdout
    port_ts: dict[str, list[float]] = {}
    for line in txt.splitlines():
        m = re.match(r"^(\d+\.\d+)\s+IP\s+172\.28\.10\.2\.(\d+)\s+>\s+172\.28\.10\.10\.9000:\s+Flags \[S\]", line)
        if m:
            port_ts.setdefault(m.group(2), []).append(float(m.group(1)))
    chains = []
    for port, ts_list in port_ts.items():
        if len(ts_list) >= 3:
            deltas = [round(ts_list[i] - ts_list[i - 1], 3) for i in range(1, len(ts_list))]
            cum = [round(ts_list[i] - ts_list[0], 3) for i in range(len(ts_list))]
            chains.append({"src_port": port, "syn_count": len(ts_list), "gaps_s": deltas, "cumulative_s": cum})
    chains.sort(key=lambda x: (-x["syn_count"], x["src_port"]))
    pcap_bytes = (ROOT / "data" / "pcaps" / "e2_syn_retrans.pcap").stat().st_size
    print(f"  e2_syn_retrans.pcap ({pcap_bytes}B): {len(txt.splitlines())} lines, chains>=3={len(chains)}, sample={chains[:2]}")
    return {"pcap_bytes": pcap_bytes, "pcap_lines": len(txt.splitlines()), "chains_sample": chains[:8], "raw_head": "\n".join(txt.splitlines()[:30])}


def fix_e7_check_syncookies_0_and_error_detail() -> dict[str, Any]:
    print("=== [Fix 3] E7 Check tcp_syncookies=0 sysctl + flood error breakdown ===")
    # Check what sysctl net.ipv4.tcp_syncookies inside server reports before & after SERVER_SYNCOOKIES=0
    chk_write = dexec("server", "sysctl -w net.ipv4.tcp_syncookies=0 2>&1; sysctl net.ipv4.tcp_syncookies 2>&1").stdout.strip()
    print(f"  In-container sysctl test: {chk_write!r}")

    # Test bringing up server with SERVER_SYNCOOKIES=0 explicitly in docker-compose env
    env_off = dict(os.environ)
    env_off["SERVER_SYNCOOKIES"] = "0"
    env_off["SERVER_SOMAXCONN"] = "16"
    subprocess.run([DOCKER, "compose", "-f", str(COMPOSE_FILE), "up", "-d", "--force-recreate", "--no-deps", "server"], env=env_off, capture_output=True, text=True, check=True)
    time.sleep(2.0)
    val_off = dexec("server", "sysctl net.ipv4.tcp_syncookies net.core.somaxconn 2>&1").stdout.strip()
    print(f"  After SERVER_SYNCOOKIES=0 recreate: {val_off!r}")

    dexec("router", "iptables -I FORWARD -s 172.28.50.0/24 -p tcp --tcp-flags RST RST -j DROP", check=True)
    results = []
    try:
        for mode_label, cookies_val in [("cookies_0_recreated", 0), ("cookies_1_recreated", 1)]:
            if cookies_val == 1:
                env_on = dict(os.environ)
                env_on["SERVER_SYNCOOKIES"] = "1"
                env_on["SERVER_SOMAXCONN"] = "16"
                subprocess.run([DOCKER, "compose", "-f", str(COMPOSE_FILE), "up", "-d", "--force-recreate", "--no-deps", "server"], env=env_on, capture_output=True, text=True, check=True)
                time.sleep(2.0)
            actual_sysctl = dexec("server", "sysctl -n net.ipv4.tcp_syncookies net.core.somaxconn").stdout.split()
            dexec("server", "rm -f /tmp/e7_cmp.db*")
            start_exam_server_in_container("server_async.py", backlog=16, somaxconn=16, syncookies=cookies_val, max_prelogin_ip=600, db_path="/tmp/e7_cmp.db")
            dexec("server", "sysctl -w net.ipv4.tcp_max_syn_backlog=16 >/dev/null 2>&1 || true")
            before = parse_nstat(dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows").stdout)
            dexec("attacker", "nohup timeout 7s hping3 -S -p 9000 --flood 172.28.50.2 >/dev/null 2>&1 &")
            time.sleep(1.5)
            ss_syn = dexec("server", "echo SYN_RECV:$(ss -tan state syn-recv | wc -l)").stdout.strip()
            legit = dexec("clients-lab", "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 50 --mode full_exam --burst-window 2.0 --saves 2 --csv-out /tmp/e7_legit_cmp.csv", timeout=45).stdout
            dexec("attacker", "pkill -9 hping3 || true")
            after = parse_nstat(dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows").stdout)
            deltas = {k: after.get(k, 0) - before.get(k, 0) for k in after}
            ec: Counter[str] = Counter()
            for r in csv.DictReader(dexec("clients-lab", "cat /tmp/e7_legit_cmp.csv").stdout.splitlines()):
                if r.get("result") != "ok":
                    ec[r.get("error_code") or "UNKNOWN"] += 1
            idx = legit.rfind("{")
            lj = json.loads(legit[idx:]) if idx != -1 else {}
            row = {
                "mode": mode_label,
                "actual_sysctl": actual_sysctl,
                "legit_submitted": lj.get("submitted_clients", 0),
                "legit_errors": lj.get("error_records", 0),
                "error_breakdown": dict(ec),
                "nstat_deltas": deltas,
                "ss_syn": ss_syn,
            }
            results.append(row)
            print(f"  {mode_label} (sysctl={actual_sysctl}): sub={row['legit_submitted']}/50 err={dict(ec)} nstat={deltas}")
    finally:
        dexec("attacker", "pkill -9 hping3 || true")
        dexec("router", "iptables -D FORWARD -s 172.28.50.0/24 -p tcp --tcp-flags RST RST -j DROP 2>/dev/null || true")
    return {"sysctl_probe": chk_write, "runs": results}


def main() -> None:
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(2.0)
    try:
        r_e3 = fix_e3_per_save_fast_busy()
        r_e2 = fix_e2_1_3_7_syn_pcap()
        r_e7 = fix_e7_check_syncookies_0_and_error_detail()
        existing = json.loads((RAW_DIR / "docker_re_eval.json").read_text(encoding="utf-8"))
        existing["e3_per_save_fast_busy"] = r_e3
        existing["e2_syn_retrans_fixed"] = r_e2
        existing["e7_syncookies_ab_probe"] = r_e7
        (RAW_DIR / "docker_re_eval.json").write_text(json.dumps(existing, indent=2), encoding="utf-8")
        print("Updated docker_re_eval.json cleanly!")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
