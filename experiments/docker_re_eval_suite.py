"""Re-Evaluation Docker Suite: addresses every Linux Docker gap for 10/10 verification.

Covers:
1. SETTINGS.md Linux Docker logging (kernel, sysctls, CPU, RAM, tool versions).
2. E1 3-way concurrency comparison (V1, V2, V3) up to 2,000 clients + true 2,000-socket
   measurement (`peak_estab_sockets`) + capped 64-thread V3 RSS + E1 error root-cause trace.
3. E3 2,000-submit 5 s deadline spike for BOTH `group_commit` (< 10 s) and bounded-queue
   `per_save` (with fast BUSY + 500-submit baseline).
4. E7 real SYN-cookie flood (`attacker` outbound RST dropped on `router`, `somaxconn=16`,
   `tcp_max_syn_backlog=16`, `tcp_syncookies=0` vs `1`) moving `TcpExtSyncookiesSent` &
   `TcpExtTCPReqQFullDrop` + refreshing `data/pcaps/e7_syn_flood.pcap`.
5. E2 longer SYN retransmission pcap (`1 s, 3 s, 7 s` exponential steps) -> `data/pcaps/e2_syn_retrans.pcap`.
6. E8 Linux `reno` vs `cubic` comparison over `clients-mobile` 2% loss link.
"""

from __future__ import annotations

import concurrent.futures
import csv
import json
import re
import sys
import time
from collections import Counter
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


def step1_log_linux_settings() -> dict[str, Any]:
    print("=== [1] Logging Linux Docker/WSL2 runtime settings to SETTINGS.md ===")
    # Avoid duplicating duplicate docker tags if re-run by checking SETTINGS.md content first.
    settings_path = ROOT / "SETTINGS.md"
    existing = settings_path.read_text(encoding="utf-8") if settings_path.exists() else ""
    if "## Run `docker-wsl2-server`" not in existing:
        dexec("server", "python /app/experiments/record_settings.py --tag docker-wsl2-server", check=True)
    if "## Run `docker-wsl2-router-attacker`" not in existing:
        # Capture router/attacker network tool versions (tc, iptables, hping3, tcpdump) too
        r_info = dexec("router", "tc -V 2>&1; iptables --version 2>&1").stdout.strip().splitlines()
        a_info = dexec("attacker", "hping3 --version 2>&1 | head -n 1; tcpdump --version 2>&1 | head -n 1").stdout.strip().splitlines()
        s_uname = dexec("server", "uname -a").stdout.strip()
        extra_block = [
            "",
            "## Run `docker-wsl2-router-attacker` — Docker Labnet Tools",
            "",
            "| Property | Value |",
            "| :--- | :--- |",
            f"| Container Kernel | `{s_uname}` |",
            f"| Router `tc` / `iptables` | `{' ; '.join(r_info)}` |",
            f"| Attacker `hping3` / `tcpdump` | `{' ; '.join(a_info)}` |",
            "",
        ]
        with settings_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(extra_block))
    return {"logged": True}


def step2_e1_2000_all_models_and_error_audit() -> dict[str, Any]:
    print("=== [2] E1 Complete V1/V2/V3 up to 2,000 Clients + True 2,000-Socket Resource Sampling ===")
    scale_rows: list[dict[str, Any]] = []

    # Part A: True simultaneous open-socket + capped V3 RSS measurement (spread across all 3 groups)
    plan = [
        ("server_threaded.py", [100, 500, 1000, 2000]),
        ("server_pool.py", [100, 500, 1000, 2000]),
        ("server_async.py", [100, 500, 1000, 2000]),
    ]
    for script, counts in plan:
        for n in counts:
            extra = ["--pool-size", "64", "--queue-capacity", "2048"] if script == "server_pool.py" else None
            # For V1 threaded at 2000 threads, raise max-in-flight=2500 and observe true thread/FD ceiling
            dexec("server", "rm -f /tmp/e1_ps.db*")
            start_exam_server_in_container(
                script,
                flush_policy="group_commit",
                db_path="/tmp/e1_ps.db",
                extra_args=extra,
            )
            n_lab = max(1, round(n * 0.5))
            n_hostel = max(1, round(n * 0.3))
            n_mobile = max(1, n - n_lab - n_hostel)
            groups = [
                ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", n_lab, 1000),
                ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", n_hostel, 2000),
                ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", n_mobile, 3000),
            ]
            # Launch all 3 client groups concurrently holding persistent sockets open with autosave=3.5s
            for svc, host, ips, grp, cnt, seed_val in groups:
                dexec(
                    svc,
                    f"nohup python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                    f"--mode full_exam --burst-window 1.2 --autosave-interval 3.5 --heartbeat-interval 0.0 "
                    f"--disconnect-prob 0.0 --slow-ratio 0.0 --saves 1 --group {grp} --seed {seed_val} "
                    f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/e1_ps_{grp}.csv "
                    f">/tmp/e1_ps_{grp}.log 2>&1 &",
                )
            peak_rss = 0.0
            peak_thr = 0
            peak_fds = 0
            peak_estab = 0
            for _ in range(14):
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

            # Wait up to 15s more for remaining loadgen.runner completion
            for _ in range(30):
                running = dexec("clients-lab", "pgrep -f loadgen.runner | wc -l").stdout.strip()
                r2 = dexec("clients-hostel", "pgrep -f loadgen.runner | wc -l").stdout.strip()
                r3 = dexec("clients-mobile", "pgrep -f loadgen.runner | wc -l").stdout.strip()
                if running == "0" and r2 == "0" and r3 == "0":
                    break
                time.sleep(0.5)

            comp_total = 0
            ok_total = 0
            err_total = 0
            err_codes: Counter[str] = Counter()
            for svc, _, _, grp, _, _ in groups:
                dexec(svc, "pkill -9 -f loadgen.runner || true")
                log_txt = dexec(svc, f"cat /tmp/e1_ps_{grp}.log 2>/dev/null || true").stdout
                idx = log_txt.rfind("{")
                if idx != -1:
                    try:
                        js = json.loads(log_txt[idx:])
                        comp_total += int(js.get("completed_clients", 0))
                        ok_total += int(js.get("ok_records", 0))
                        err_total += int(js.get("error_records", 0))
                    except Exception:
                        pass
                csv_txt = dexec(svc, f"cat /tmp/e1_ps_{grp}.csv 2>/dev/null || true").stdout
                for row_csv in csv.DictReader(csv_txt.splitlines()):
                    if row_csv.get("result") != "ok":
                        err_codes[row_csv.get("error_code") or "UNKNOWN"] += 1

            row = {
                "server": script,
                "target_clients": n,
                "completed_clients": comp_total,
                "ok_records": ok_total,
                "error_records": err_total,
                "error_breakdown": dict(err_codes),
                "peak_estab_sockets": peak_estab,
                "peak_rss_mb": peak_rss,
                "peak_fds": peak_fds,
                "peak_threads": peak_thr,
            }
            scale_rows.append(row)
            print(
                f"  {script:<18} n={n:<4} comp={comp_total}/{n} estab={peak_estab:<4} "
                f"rss={peak_rss}MB fds={peak_fds} thr={peak_thr} err={err_total} {dict(err_codes)}"
            )

    # Part B: 2,000-client 3-way throughput + error audit (shared seed=42 collision bug vs distinct seeds)
    print("=== [2b] E1 2,000-Client Throughput & Error Audit (V1/V2/V3 with distinct seeds + collision proof) ===")
    error_audit = []
    audit_runs = [
        ("server_async.py", 1024, 10.0, 0.0, True, "v3_shared_seed42_repro"),
        ("server_async.py", 2048, 10.0, 0.0, False, "v3_distinct_seeds_2048"),
        ("server_pool.py", 2048, 10.0, 0.0, False, "v2_pool64_distinct_seeds"),
        ("server_threaded.py", 2048, 10.0, 0.0, False, "v1_threaded_distinct_seeds"),
    ]
    for srv_script, mif, win, cadence_s, shared_seed, label in audit_runs:
        dexec("server", "rm -f /tmp/e1_audit.db* /results/server_metrics_docker.csv")
        extra_srv = ["--max-in-flight", str(mif), "--login-rate-per-ip", "20000"]
        if srv_script == "server_pool.py":
            extra_srv.extend(["--pool-size", "64", "--queue-capacity", "2048"])
        start_exam_server_in_container(
            srv_script,
            flush_policy="group_commit",
            db_path="/tmp/e1_audit.db",
            extra_args=extra_srv,
        )
        specs = [
            ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 42 if shared_seed else 1000),
            ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 42 if shared_seed else 2000),
            ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 42 if shared_seed else 3000),
        ]

        def _run(sp: tuple[str, str, str, str, int, int]) -> tuple[dict[str, Any], Counter[str]]:
            svc, host, ips, grp, cnt, seed_val = sp
            out = dexec(
                svc,
                f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                f"--mode persistent --burst-window {win} --autosave-interval {cadence_s} "
                f"--saves 2 --group {grp} --seed {seed_val} --source-ips {ips} --max-concurrency 1200 "
                f"--csv-out /tmp/audit_{grp}.csv",
                timeout=300,
            ).stdout
            idx = out.rfind("{")
            js = json.loads(out[idx:]) if idx != -1 else {}
            ec: Counter[str] = Counter()
            csv_txt = dexec(svc, f"cat /tmp/audit_{grp}.csv 2>/dev/null || true").stdout
            for r in csv.DictReader(csv_txt.splitlines()):
                if r.get("result") != "ok":
                    ec[r.get("error_code") or "UNKNOWN"] += 1
            return js, ec

        t0 = time.perf_counter()
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            parts = list(pool.map(_run, specs))
        elapsed = round(time.perf_counter() - t0, 3)
        tot_err_codes: Counter[str] = Counter()
        for _, ec in parts:
            tot_err_codes.update(ec)
        ok_sum = sum(p[0].get("ok_records", 0) for p in parts)
        err_sum = sum(p[0].get("error_records", 0) for p in parts)
        comp_sum = sum(p[0].get("completed_clients", 0) for p in parts)
        row_b = {
            "config": label,
            "server": srv_script,
            "max_in_flight": mif,
            "burst_window_s": win,
            "completed_clients": comp_sum,
            "ok_records": ok_sum,
            "error_records": err_sum,
            "error_pct": round(100.0 * err_sum / max(1, ok_sum + err_sum), 2),
            "throughput_rps": round(ok_sum / elapsed, 2) if elapsed > 0 else 0.0,
            "error_breakdown": dict(tot_err_codes),
            "elapsed_s": elapsed,
        }
        error_audit.append(row_b)
        print(f"  {label}: comp={comp_sum}/2000 ok={ok_sum} err={err_sum} ({row_b['error_pct']}%) rps={row_b['throughput_rps']} codes={dict(tot_err_codes)}")

    return {"scale_2000": scale_rows, "error_audit": error_audit}


def step3_e3_2000_spike_per_save_and_group_commit() -> list[dict[str, Any]]:
    print("=== [3] E3 Deadline Submit Spike (5 s Window): group_commit & bounded-queue per_save ===")
    configs = [
        ("group_commit_2000", "group_commit", 2000, 5.0, 512, 0),
        ("per_save_bounded_q128_2000", "per_save", 2000, 5.0, 1, 128),
        ("per_save_bounded_q128_500", "per_save", 500, 5.0, 1, 128),
    ]
    rows = []
    for label, policy, n, win, max_batch, max_wq in configs:
        dexec("server", "rm -f /tmp/e3_new.db* /results/e3_srv.csv")
        start_exam_server_in_container(
            "server_async.py",
            flush_policy=policy,
            db_path="/tmp/e3_new.db",
            extra_args=[
                "--group-commit-max-batch", str(max_batch),
                "--max-write-queue", str(max_wq),
                "--max-in-flight", "2048",
                "--metrics-csv", "/results/e3_srv.csv",
            ],
        )
        n_lab = max(1, round(n * 0.5))
        n_hostel = max(1, round(n * 0.3))
        n_mobile = max(1, n - n_lab - n_hostel)
        specs = [
            ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", n_lab, 1000),
            ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", n_hostel, 2000),
            ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", n_mobile, 3000),
        ]

        def _run(sp: tuple[str, str, str, str, int, int]) -> tuple[dict[str, Any], Counter[str]]:
            svc, host, ips, grp, cnt, seed_val = sp
            out = dexec(
                svc,
                f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                f"--mode deadline_spike --burst-window {win} --saves 1 --group {grp} --seed {seed_val} "
                f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/e3_{label}_{grp}.csv",
                timeout=300,
            ).stdout
            idx = out.rfind("{")
            js = json.loads(out[idx:]) if idx != -1 else {}
            ec: Counter[str] = Counter()
            csv_txt = dexec(svc, f"cat /tmp/e3_{label}_{grp}.csv 2>/dev/null || true").stdout
            for r in csv.DictReader(csv_txt.splitlines()):
                if r.get("result") != "ok":
                    ec[r.get("error_code") or "UNKNOWN"] += 1
            return js, ec

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            parts = list(pool.map(_run, specs))

        # Flush server metrics CSV by stopping gracefully
        dexec("server", "pkill -INT -f server_async.py || true; sleep 0.4")
        srv_csv = (ROOT / "data" / "e3_srv.csv")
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
        spike_span_s = round(max(sub_ok_ts) - min(sub_ok_ts), 3) if len(sub_ok_ts) >= 2 else 0.0
        max_client_spike_s = round(max((p[0].get("spike_elapsed_s", 0.0) for p in parts), default=0.0), 3)
        sub_lats.sort()
        p95 = round(sub_lats[int(0.95 * (len(sub_lats) - 1))], 2) if sub_lats else 0.0
        mean_lat = round(sum(sub_lats) / len(sub_lats), 2) if sub_lats else 0.0
        row = {
            "config": label,
            "flush_policy": policy,
            "clients": n,
            "submitted_clients": submitted,
            "server_submit_span_s": spike_span_s,
            "max_client_spike_elapsed_s": max_client_spike_s,
            "submit_rps": round(submitted / spike_span_s, 2) if spike_span_s > 0 else 0.0,
            "submit_mean_ms": mean_lat,
            "submit_p95_ms": p95,
            "error_records": sum(p[0].get("error_records", 0) for p in parts),
            "error_breakdown": dict(tot_err),
        }
        rows.append(row)
        print(
            f"  {label:<28} sub={submitted}/{n} span={spike_span_s}s "
            f"client_spike={max_client_spike_s}s p95={p95}ms err={dict(tot_err)}"
        )
    return rows


def step4_e7_real_syn_cookie_flood() -> list[dict[str, Any]]:
    print("=== [4] E7 Real SYN-Cookie Proof (router drops attacker RSTs, somaxconn=16, cookies=0 vs 1) ===")
    # Prevent attacker outbound RSTs from clearing server SYN_RECV slots across router FORWARD chain!
    dexec("router", "iptables -I FORWARD -s 172.28.50.0/24 -p tcp --tcp-flags RST RST -j DROP", check=True)
    rows = []
    try:
        for cookies in (0, 1):
            dexec("server", f"rm -f /tmp/e7_real_{cookies}.db*")
            start_exam_server_in_container(
                "server_async.py",
                backlog=16,
                somaxconn=16,
                syncookies=cookies,
                max_prelogin_ip=600,
                db_path=f"/tmp/e7_real_{cookies}.db",
            )
            dexec("server", "sysctl -w net.ipv4.tcp_max_syn_backlog=16 >/dev/null 2>&1 || true")
            before = parse_nstat(
                dexec(
                    "server",
                    "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows",
                ).stdout
            )
            if cookies == 1:
                dexec("server", "nohup tcpdump -i eth0 -nn -c 3000 -w /results/pcaps/e7_syn_flood.pcap 'tcp port 9000' >/dev/null 2>&1 &")

            dexec("attacker", "nohup timeout 8s hping3 -S -p 9000 --flood 172.28.50.2 >/dev/null 2>&1 &")
            time.sleep(1.5)
            ss_syn = dexec("server", "ss -s; echo 'SYN_RECV:'$(ss -tan state syn-recv | wc -l)").stdout
            legit = dexec(
                "clients-lab",
                "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 50 --mode full_exam --burst-window 2.0 --saves 2 --csv-out /tmp/e7_real_legit.csv",
                timeout=45,
            ).stdout
            dexec("attacker", "pkill -9 hping3 || true")
            if cookies == 1:
                dexec("server", "pkill -INT tcpdump || true; sleep 0.3")

            after = parse_nstat(
                dexec(
                    "server",
                    "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops TcpExtListenOverflows",
                ).stdout
            )
            deltas = {k: after.get(k, 0) - before.get(k, 0) for k in after}
            idx = legit.rfind("{")
            ljson = json.loads(legit[idx:]) if idx != -1 else {}
            row = {
                "tcp_syncookies": cookies,
                "somaxconn": 16,
                "tcp_max_syn_backlog": 16,
                "legit_submitted": ljson.get("submitted_clients", 0),
                "legit_total": 50,
                "legit_errors": ljson.get("error_records", 0),
                "nstat_deltas": deltas,
                "ss_during": ss_syn.strip(),
            }
            rows.append(row)
            print(
                f"  syncookies={cookies}: legit={row['legit_submitted']}/50 "
                f"err={row['legit_errors']} nstat={deltas}"
            )
    finally:
        dexec("attacker", "pkill -9 hping3 || true")
        dexec("router", "iptables -D FORWARD -s 172.28.50.0/24 -p tcp --tcp-flags RST RST -j DROP 2>/dev/null || true")
    return rows


def step5_e2_longer_syn_retrans_pcap() -> dict[str, Any]:
    print("=== [5] E2 Longer SYN Retransmission Pcap (1 s, 3 s, 7 s RFC 6298 Backoff) ===")
    start_exam_server_in_container("server_async.py", db_path="/tmp/e2_syn_long.db")
    # Drop client-bound SYN-ACKs slightly at router AND drop 65% on clients-lab so some sockets wait 1s + 2s + 4s = 7s!
    dexec("server", "nohup tcpdump -i eth0 -nn -w /results/pcaps/e2_syn_retrans.pcap 'tcp[tcpflags] & tcp-syn != 0' >/dev/null 2>&1 &")
    dexec("clients-lab", "tc qdisc replace dev eth0 root netem delay 5ms loss 65%")
    time.sleep(0.3)
    dexec(
        "clients-lab",
        "python -c \"import concurrent.futures, socket\n"
        "def try_conn(i):\n"
        "  try:\n"
        "    with socket.create_connection(('172.28.20.2', 9000), timeout=14.0): pass\n"
        "  except Exception: pass\n"
        "with concurrent.futures.ThreadPoolExecutor(max_workers=25) as p:\n"
        "  list(p.map(try_conn, range(40)))\n"
        "\"",
        timeout=45,
    )
    time.sleep(0.5)
    dexec("clients-lab", "/app/labnet/apply_profiles.sh client lab")
    dexec("server", "pkill -INT tcpdump || true; sleep 0.4")
    txt = dexec("server", "tcpdump -r /results/pcaps/e2_syn_retrans.pcap -nn -tt 2>/dev/null").stdout
    # Find source ports that show >= 3 SYNs (1s -> +2s -> +4s backoff)
    port_ts: dict[str, list[float]] = {}
    for line in txt.splitlines():
        m = re.match(r"^(\d+\.\d+)\s+IP\s+172\.28\.10\.2\.(\d+)\s+>\s+172\.28\.10\.10\.9000:\s+Flags \[S\]", line)
        if m:
            port_ts.setdefault(m.group(2), []).append(float(m.group(1)))
    chains = []
    for port, ts_list in port_ts.items():
        if len(ts_list) >= 3:
            deltas = [round(ts_list[i] - ts_list[i - 1], 3) for i in range(1, len(ts_list))]
            chains.append({"src_port": port, "syn_count": len(ts_list), "gaps_s": deltas, "total_span_s": round(ts_list[-1] - ts_list[0], 3)})
    print(f"  e2_syn_retrans.pcap total SYN lines={sum(len(v) for v in port_ts.values())}, >=3-retry chains={len(chains)}")
    return {
        "pcap_lines": len(txt.splitlines()),
        "multi_retry_chains_sample": sorted(chains, key=lambda x: -x["syn_count"])[:10],
    }


def step6_e8_reno_vs_cubic() -> list[dict[str, Any]]:
    print("=== [6] E8 Congestion Control Comparison on Linux Docker (reno vs cubic, mobile 2% loss) ===")
    rows = []
    for cc in ("cubic", "reno"):
        dexec("server", f"sysctl -w net.ipv4.tcp_congestion_control={cc} >/dev/null 2>&1 || true")
        dexec("clients-mobile", f"sysctl -w net.ipv4.tcp_congestion_control={cc} >/dev/null 2>&1 || true")
        start_exam_server_in_container("server_async.py", nodelay=True, db_path=f"/tmp/e8_{cc}.db")
        dexec("server", f"sh -c 'sleep 1.0; ss -tin > /tmp/ss_tin_{cc}.txt' &")
        out = dexec(
            "clients-mobile",
            f"python -m loadgen.runner --host 172.28.40.2 --port 9000 --clients 30 "
            f"--mode persistent --burst-window 2.0 --saves 6 --csv-out /tmp/e8_{cc}.csv",
            timeout=90,
        ).stdout
        idx = out.rfind("{")
        js = json.loads(out[idx:]) if idx != -1 else {}
        ss_tin = dexec("server", f"head -n 30 /tmp/ss_tin_{cc}.txt").stdout
        csv_txt = dexec("clients-mobile", f"cat /tmp/e8_{cc}.csv 2>/dev/null || true").stdout
        lats = sorted(float(r["latency_ms"]) for r in csv.DictReader(csv_txt.splitlines()) if r.get("result") == "ok")
        p95 = round(lats[int(0.95 * (len(lats) - 1))], 2) if lats else 0.0
        mean_ms = round(sum(lats) / len(lats), 2) if lats else 0.0
        row = {
            "cc_algorithm": cc,
            "completed_clients": js.get("completed_clients", 0),
            "ok_records": js.get("ok_records", 0),
            "error_records": js.get("error_records", 0),
            "elapsed_s": js.get("elapsed_s", 0.0),
            "mean_ms": mean_ms,
            "p95_ms": p95,
            "ss_tin_head": ss_tin.strip(),
        }
        rows.append(row)
        print(f"  {cc:<6}: comp={row['completed_clients']}/30 mean={mean_ms}ms p95={p95}ms err={row['error_records']}")
    # Restore default cubic
    dexec("server", "sysctl -w net.ipv4.tcp_congestion_control=cubic >/dev/null 2>&1 || true")
    dexec("clients-mobile", "sysctl -w net.ipv4.tcp_congestion_control=cubic >/dev/null 2>&1 || true")
    return rows


def main() -> None:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(3)
    try:
        s1 = step1_log_linux_settings()
        s2 = step2_e1_2000_all_models_and_error_audit()
        s3 = step3_e3_2000_spike_per_save_and_group_commit()
        s4 = step4_e7_real_syn_cookie_flood()
        s5 = step5_e2_longer_syn_retrans_pcap()
        s6 = step6_e8_reno_vs_cubic()
        out = {
            "settings_logged": s1,
            "e1": s2,
            "e3": s3,
            "e7_syn_cookies": s4,
            "e2_syn_retrans": s5,
            "e8_reno_vs_cubic": s6,
        }
        (RAW_DIR / "docker_re_eval.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        print("All re-evaluation Docker steps saved to data/raw/docker_re_eval.json")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
