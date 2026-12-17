"""Targeted 60s Docker check for remaining evaluation gaps:
1. Verify Linux kernel tcp_syn_linear_timeouts, tcp_syn_retries, and SYN retry timer behavior.
2. Measure E7 tcp_syncookies=0 vs 1 with disconnect_prob=0 & max_retries=0 (no client retry masking)
   to see exact legit login drop/latency impact under somaxconn=16 & hping3 flood.
3. Measure actual 2,000-client steady-state network bandwidth (bytes/s -> Mbps) on exam-server eth0
   and across loadgen clients.
4. Refresh docker-wsl2-server entry in SETTINGS.md with actual host Docker version string.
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
    parse_nstat,
    start_exam_server_in_container,
)


def check_syn_sysctls() -> dict[str, str]:
    print("=== [Gap 1] Verifying Linux kernel SYN timeout / retry sysctls ===")
    cmd = (
        "sysctl net.ipv4.tcp_syn_retries net.ipv4.tcp_synack_retries "
        "net.ipv4.tcp_syn_linear_timeouts net.ipv4.tcp_rto_min_us "
        "net.core.somaxconn net.ipv4.tcp_max_syn_backlog 2>&1"
    )
    srv = dexec("server", cmd).stdout.strip()
    cli = dexec("clients-lab", cmd).stdout.strip()
    print("  server:", srv.replace("\n", " | "))
    print("  clients-lab:", cli.replace("\n", " | "))
    return {"server": srv, "clients_lab": cli}


def measure_e7_no_retry_ab() -> list[dict[str, Any]]:
    print("=== [Gap 2] E7 SYN-Cookie A/B with disconnect_prob=0 & max_retries=0 (no retry masking) ===")
    dexec("router", "iptables -I FORWARD -s 172.28.50.0/24 -p tcp --tcp-flags RST RST -j DROP", check=True)
    results = []
    try:
        for cookies in (0, 1):
            env = dict(os.environ)
            env["SERVER_SYNCOOKIES"] = str(cookies)
            env["SERVER_SOMAXCONN"] = "16"
            subprocess.run(
                [DOCKER, "compose", "-f", str(COMPOSE_FILE), "up", "-d", "--force-recreate", "--no-deps", "server"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            time.sleep(2.0)
            actual_sysctl = dexec("server", "sysctl -n net.ipv4.tcp_syncookies net.core.somaxconn").stdout.split()
            dexec("server", "rm -f /tmp/e7_nr.db*")
            start_exam_server_in_container(
                "server_async.py",
                backlog=16,
                somaxconn=16,
                syncookies=cookies,
                max_prelogin_ip=600,
                db_path="/tmp/e7_nr.db",
            )
            dexec("server", "sysctl -w net.ipv4.tcp_max_syn_backlog=16 >/dev/null 2>&1 || true")
            before = parse_nstat(
                dexec(
                    "server",
                    "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows",
                ).stdout
            )
            dexec("attacker", "nohup timeout 7s hping3 -S -p 9000 --flood 172.28.50.2 >/dev/null 2>&1 &")
            time.sleep(1.2)
            ss_syn = dexec("server", "echo SYN_RECV:$(ss -tan state syn-recv | wc -l)").stdout.strip()
            # Run 50 legit lab clients with max_retries=0, disconnect_prob=0.0, connect_timeout_s=2.0
            cli_py = (
                "python -c \""
                "import asyncio, json, time\n"
                "from loadgen.client import ClientConfig, ExamClient\n"
                "async def run_one(i):\n"
                "  cfg = ClientConfig(host='172.28.20.2', port=9000, group='lab', seed=100+i, "
                "max_retries=0, disconnect_prob=0.0, slow_client=False, connect_timeout_s=2.0, request_timeout_s=3.0)\n"
                "  c = ExamClient(f'nr-{i}', cfg)\n"
                "  t0 = time.perf_counter()\n"
                "  try:\n"
                "    r = await c.login()\n"
                "    await c.close()\n"
                "    return (bool(r.get('ok')), round((time.perf_counter()-t0)*1000,2), '')\n"
                "  except Exception as e:\n"
                "    await c.close()\n"
                "    return (False, round((time.perf_counter()-t0)*1000,2), type(e).__name__)\n"
                "async def main():\n"
                "  res = await asyncio.gather(*(run_one(i) for i in range(50)))\n"
                "  ok = sum(1 for x in res if x[0])\n"
                "  lats = sorted(x[1] for x in res)\n"
                "  errs = {}\n"
                "  for _, _, e in res:\n"
                "    if e: errs[e] = errs.get(e, 0) + 1\n"
                "  print(json.dumps({'ok': ok, 'total': 50, 'p95_ms': lats[int(0.95*(len(lats)-1))], 'mean_ms': round(sum(lats)/len(lats),2), 'errs': errs}))\n"
                "asyncio.run(main())\n"
                "\""
            )
            legit_out = dexec("clients-lab", cli_py, timeout=30).stdout.strip()
            dexec("attacker", "pkill -9 hping3 || true")
            after = parse_nstat(
                dexec(
                    "server",
                    "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows",
                ).stdout
            )
            deltas = {k: after.get(k, 0) - before.get(k, 0) for k in after}
            last_line = next((ln for ln in reversed(legit_out.splitlines()) if ln.strip().startswith("{")), "{}")
            lj = json.loads(last_line)
            row = {
                "tcp_syncookies": cookies,
                "actual_sysctl": actual_sysctl,
                "legit": lj,
                "nstat_deltas": deltas,
                "ss_syn": ss_syn,
            }
            results.append(row)
            print(f"  cookies={cookies}: legit_ok={lj.get('ok')}/50 p95={lj.get('p95_ms')}ms errs={lj.get('errs')} nstat={deltas}")
    finally:
        dexec("attacker", "pkill -9 hping3 || true")
        dexec("router", "iptables -D FORWARD -s 172.28.50.0/24 -p tcp --tcp-flags RST RST -j DROP 2>/dev/null || true")
        # Restore SERVER_SYNCOOKIES=1 on server
        env_r = dict(os.environ)
        env_r["SERVER_SYNCOOKIES"] = "1"
        env_r["SERVER_SOMAXCONN"] = "1024"
        subprocess.run(
            [DOCKER, "compose", "-f", str(COMPOSE_FILE), "up", "-d", "--force-recreate", "--no-deps", "server"],
            env=env_r,
            capture_output=True,
            text=True,
            check=True,
        )
        time.sleep(2.0)
    return results


def measure_2000_bandwidth() -> dict[str, Any]:
    print("=== [Gap 3] Measuring real 2,000-client Docker bandwidth via /proc/net/dev ===")
    dexec("server", "rm -f /tmp/bw.db*")
    start_exam_server_in_container("server_async.py", flush_policy="group_commit", db_path="/tmp/bw.db", extra_args=["--max-in-flight", "2048"])

    def _read_rx_tx() -> tuple[int, int]:
        out = dexec("server", "awk '/eth0:/ {print $2, $10}' /proc/net/dev").stdout.strip().split()
        return (int(out[0]), int(out[1])) if len(out) >= 2 else (0, 0)

    rx0, tx0 = _read_rx_tx()
    t0 = time.perf_counter()
    specs = [
        ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000),
        ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000),
        ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000),
    ]

    def _run(sp: tuple[str, str, str, str, int, int]) -> dict[str, Any]:
        svc, host, ips, grp, cnt, seed_val = sp
        out = dexec(
            svc,
            f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
            f"--mode full_exam --burst-window 10.0 --autosave-interval 0.2 --heartbeat-interval 0.2 "
            f"--saves 3 --disconnect-prob 0.05 --slow-ratio 0.0 --group {grp} --seed {seed_val} "
            f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/bw_{grp}.csv",
            timeout=120,
        ).stdout
        idx = out.rfind("{")
        return json.loads(out[idx:]) if idx != -1 else {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        parts = list(pool.map(_run, specs))
    elapsed = time.perf_counter() - t0
    rx1, tx1 = _read_rx_tx()
    rx_bytes = max(0, rx1 - rx0)
    tx_bytes = max(0, tx1 - tx0)
    total_mbps = round(((rx_bytes + tx_bytes) * 8.0) / (elapsed * 1_000_000.0), 3)
    ok_sum = sum(p.get("ok_records", 0) for p in parts)
    comp_sum = sum(p.get("completed_clients", 0) for p in parts)
    err_sum = sum(p.get("error_records", 0) for p in parts)
    res = {
        "clients": 2000,
        "completed_clients": comp_sum,
        "ok_records": ok_sum,
        "error_records": err_sum,
        "elapsed_s": round(elapsed, 3),
        "rx_bytes": rx_bytes,
        "tx_bytes": tx_bytes,
        "rx_mbps": round((rx_bytes * 8.0) / (elapsed * 1_000_000.0), 3),
        "tx_mbps": round((tx_bytes * 8.0) / (elapsed * 1_000_000.0), 3),
        "total_mbps": total_mbps,
    }
    print(f"  2000-client full_exam: comp={comp_sum}/2000 elapsed={res['elapsed_s']}s rx={rx_bytes}B tx={tx_bytes}B total_bw={total_mbps} Mbps")
    return res


def update_settings_docker_line() -> None:
    host_docker = subprocess.check_output([DOCKER, "--version"], text=True).strip()
    settings_path = ROOT / "SETTINGS.md"
    txt = settings_path.read_text(encoding="utf-8")
    # Update container entry if it says Docker: not installed under docker-wsl2-server
    old = "| Docker | `not installed` |\n| `net.core.somaxconn` | `1024` |"
    new = f"| Docker | `Inside container (Host: {host_docker})` |\n| `net.core.somaxconn` | `1024` |"
    if old in txt:
        settings_path.write_text(txt.replace(old, new, 1), encoding="utf-8")
        print(f"  Updated SETTINGS.md host Docker string -> {host_docker}")


def main() -> None:
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(2.0)
    try:
        syn = check_syn_sysctls()
        e7_nr = measure_e7_no_retry_ab()
        bw = measure_2000_bandwidth()
        update_settings_docker_line()
        existing = json.loads((RAW_DIR / "docker_re_eval.json").read_text(encoding="utf-8"))
        # Remove invalid earlier sysctl-denied E7 run & replace with verified A/B runs
        existing.pop("e7_syn_cookies", None)
        existing["syn_sysctls"] = syn
        existing["e7_syncookies_no_retry_ab"] = e7_nr
        existing["e1_2000_measured_bandwidth"] = bw
        (RAW_DIR / "docker_re_eval.json").write_text(json.dumps(existing, indent=2), encoding="utf-8")
        print("Saved verified gap metrics to data/raw/docker_re_eval.json")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
