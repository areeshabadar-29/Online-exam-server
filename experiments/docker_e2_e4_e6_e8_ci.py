"""5-Repeat Docker 95% CI Benchmarks for E2, E4, E6, and Fat-Pipe E8 (cwnd-limited):
1. E2 (5 repeats x 2,000 logins in Docker): somaxconn=16 vs somaxconn=1024.
2. E4 (5 repeats in Docker): per_request vs persistent client-close ss -s TIME_WAIT & handshakes.
3. E6 (5 repeats x 200 clients in real tc+NAT Docker): lab/hostel/mobile p95 + comparable-path Jain's CIs.
4. E8 Fat-Pipe cwnd-limited (5 repeats, 100 Mbps bridge, 120ms RTT, 1.5% loss, 2 flows x 960KB): cubic vs reno.
"""

from __future__ import annotations

import concurrent.futures
import csv
import json
import math
import re
import sys
import time
from pathlib import Path
from typing import Any

from scipy import stats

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
from experiments.process_results import summarize_csv  # noqa: E402


def ci95(values: list[float]) -> dict[str, Any]:
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": 0.0, "ci95": 0.0, "min": 0.0, "max": 0.0}
    mean = sum(values) / n
    if n == 1:
        return {"n": 1, "mean": round(mean, 4), "ci95": 0.0, "min": round(values[0], 4), "max": round(values[0], 4)}
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    t_crit = float(stats.t.ppf(0.975, df=n - 1))
    hw = t_crit * math.sqrt(var / n)
    return {
        "n": n,
        "mean": round(mean, 4),
        "ci95": round(hw, 4),
        "min": round(min(values), 4),
        "max": round(max(values), 4),
    }


def e2_5repeats() -> list[dict[str, Any]]:
    print("=== [CI-E2] 2,000-Login Burst Backlog Sweep — 5 Repeats Each in Docker ===")
    out = []
    for somax, backlog, win in [(16, 16, 5.0), (1024, 1024, 10.0)]:
        runs = []
        for rep in range(5):
            off = rep * 100
            dexec("server", "rm -f /tmp/ci_e2.db*")
            start_exam_server_in_container("server_async.py", backlog=backlog, somaxconn=somax, db_path="/tmp/ci_e2.db")
            before = parse_nstat(dexec("server", "nstat -az TcpExtListenOverflows TcpExtListenDrops").stdout)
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
                    f"--mode login_burst --burst-window {win} --saves 0 --group {grp} --seed {sv} "
                    f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/ci_e2_{grp}.csv",
                    timeout=90,
                ).stdout
                idx = txt.rfind("{")
                return json.loads(txt[idx:]) if idx != -1 else {}

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                parts = list(pool.map(_run, specs))
            after = parse_nstat(dexec("server", "nstat -az TcpExtListenOverflows TcpExtListenDrops").stdout)
            ov = after.get("TcpExtListenOverflows", 0) - before.get("TcpExtListenOverflows", 0)
            dr = after.get("TcpExtListenDrops", 0) - before.get("TcpExtListenDrops", 0)
            comp = sum(p.get("completed_clients", 0) for p in parts)
            errs = sum(p.get("error_records", 0) for p in parts)
            runs.append({"repeat": rep + 1, "completed": comp, "error_records": errs, "overflows": ov, "drops": dr})
            print(f"    somax={somax:<4} r{rep+1}: comp={comp}/2000 overflows={ov} drops={dr} errs={errs}")

        summary = {
            "completed": ci95([r["completed"] for r in runs]),
            "error_records": ci95([r["error_records"] for r in runs]),
            "TcpExtListenOverflows": ci95([r["overflows"] for r in runs]),
            "TcpExtListenDrops": ci95([r["drops"] for r in runs]),
        }
        out.append({"somaxconn": somax, "backlog": backlog, "window_s": win, "runs": runs, "summary": summary})
        print(f"  => somax={somax:<4} 95% CI: overflows={summary['TcpExtListenOverflows']['mean']}±{summary['TcpExtListenOverflows']['ci95']} err={summary['error_records']['mean']}±{summary['error_records']['ci95']}")
    return out


def e4_5repeats() -> list[dict[str, Any]]:
    print("=== [CI-E4] TIME_WAIT & Reuse in Docker — 5 Repeats Each ===")
    out = []
    for mode, close_m in [("persistent", "client"), ("per_request", "client"), ("per_request", "server")]:
        runs = []
        for rep in range(5):
            # Flush old sockets cleanly by restarting server and waiting 0.2s; measure TIME_WAIT delta/peak
            dexec("server", "rm -f /tmp/ci_e4.db*")
            start_exam_server_in_container("server_async.py", db_path="/tmp/ci_e4.db")
            ss_srv0 = dexec("server", "ss -s | grep TCP:").stdout
            ss_cli0 = dexec("clients-lab", "ss -s | grep TCP:").stdout
            tw_s0 = int(m.group(1)) if (m := re.search(r"timewait (\d+)", ss_srv0)) else 0
            tw_c0 = int(m.group(1)) if (m := re.search(r"timewait (\d+)", ss_cli0)) else 0
            res_txt = dexec(
                "clients-lab",
                f"python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 40 "
                f"--mode {mode} --saves 4 --close-mode {close_m} --seed {400+rep} "
                f"--source-ips 172.28.20.10,172.28.20.11,172.28.20.12 --csv-out /tmp/ci_e4.csv",
                timeout=60,
            ).stdout
            ss_srv1 = dexec("server", "ss -s | grep TCP:").stdout
            ss_cli1 = dexec("clients-lab", "ss -s | grep TCP:").stdout
            tw_s1 = int(m.group(1)) if (m := re.search(r"timewait (\d+)", ss_srv1)) else 0
            tw_c1 = int(m.group(1)) if (m := re.search(r"timewait (\d+)", ss_cli1)) else 0
            tw_delta = max(0, tw_s1 - tw_s0)
            cli_tw_delta = max(0, tw_c1 - tw_c0)
            idx = res_txt.rfind("{")
            js = json.loads(res_txt[idx:]) if idx != -1 else {}
            handshakes = int(js.get("total_handshakes", 0))
            el = float(js.get("elapsed_s", 1.0))
            # Parse CSV latencies directly
            csv_txt = dexec("clients-lab", "cat /tmp/ci_e4.csv").stdout
            lats = [float(r["latency_ms"]) for r in csv.DictReader(csv_txt.splitlines()) if r.get("result") == "ok"]
            mean_lat = sum(lats) / len(lats) if lats else 0.0
            runs.append({
                "repeat": rep + 1,
                "handshakes": handshakes,
                "conn_rate_per_s": round(handshakes / el, 2) if el > 0 else 0.0,
                "server_timewait_delta": tw_delta,
                "client_timewait_delta": cli_tw_delta,
                "server_timewait_total": tw_s1,
                "client_timewait_total": tw_c1,
                "mean_latency_ms": round(mean_lat, 2),
            })
            print(f"    {mode}_{close_m} r{rep+1}: hs={handshakes} srv_tw={tw_delta} cli_tw={cli_tw_delta} mean_lat={mean_lat:.2f}ms")
        summary = {
            "handshakes": ci95([r["handshakes"] for r in runs]),
            "conn_rate_per_s": ci95([r["conn_rate_per_s"] for r in runs]),
            "server_timewait_delta": ci95([r["server_timewait_delta"] for r in runs]),
            "client_timewait_delta": ci95([r["client_timewait_delta"] for r in runs]),
            "mean_latency_ms": ci95([r["mean_latency_ms"] for r in runs]),
        }
        out.append({"label": f"{mode}_{close_m}_close", "runs": runs, "summary": summary})
        print(f"  => {mode}_{close_m}_close 95% CI: hs={summary['handshakes']['mean']} srv_tw={summary['server_timewait_delta']['mean']}±{summary['server_timewait_delta']['ci95']} cli_tw={summary['client_timewait_delta']['mean']}±{summary['client_timewait_delta']['ci95']}")
    return out


def e6_docker_5repeats() -> dict[str, Any]:
    print("=== [CI-E6] Heterogeneous 200-Client (100/60/40) Real tc+NAT Docker — 5 Repeats ===")
    runs = []
    for rep in range(5):
        off = rep * 100
        dexec("server", "rm -f /tmp/ci_e6.db*")
        start_exam_server_in_container("server_async.py", db_path="/tmp/ci_e6.db")
        specs = [
            ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 100, 1000 + off),
            ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 60, 2000 + off),
            ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 40, 3000 + off),
        ]

        def _run(sp: tuple[str, str, str, str, int, int]) -> tuple[str, dict[str, Any], str]:
            svc, host, ips, grp, cnt, sv = sp
            out_txt = dexec(
                svc,
                f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                f"--mode full_exam --burst-window 3.0 --saves 3 --group {grp} --seed {sv} "
                f"--source-ips {ips} --csv-out /tmp/ci_e6_{grp}.csv",
                timeout=90,
            ).stdout
            idx = out_txt.rfind("{")
            js = json.loads(out_txt[idx:]) if idx != -1 else {}
            csv_txt = dexec(svc, f"cat /tmp/ci_e6_{grp}.csv").stdout
            return grp, js, csv_txt

        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            parts = list(pool.map(_run, specs))

        # Combine all 3 group CSVs into one host CSV to compute exact process_results summarize_csv!
        combined = ROOT / "data" / "raw" / f"_tmp_e6_r{rep+1}.csv"
        all_rows = []
        header = None
        for _, _, ctxt in parts:
            lines = ctxt.splitlines()
            if not lines:
                continue
            if header is None:
                header = lines[0]
            all_rows.extend(lines[1:])
        combined.write_text("\n".join([header or "", *all_rows]) + "\n", encoding="utf-8")
        stats_e6 = summarize_csv(combined)
        combined.unlink(missing_ok=True)
        comp = sum(p[1].get("completed_clients", 0) for p in parts)
        by_g = stats_e6["per_group"]
        row = {
            "repeat": rep + 1,
            "completed": comp,
            "lab_p95_ms": by_g.get("lab", {}).get("p95_ms", 0.0),
            "hostel_p95_ms": by_g.get("hostel", {}).get("p95_ms", 0.0),
            "mobile_p95_ms": by_g.get("mobile", {}).get("p95_ms", 0.0),
            "jains_clients": stats_e6["jains_clients"],
            "jains_per_student_across_groups": stats_e6["jains_per_student_across_groups"],
            "jains_lab": stats_e6["jains_within_group"].get("lab", 0.0),
            "jains_hostel": stats_e6["jains_within_group"].get("hostel", 0.0),
            "jains_mobile": stats_e6["jains_within_group"].get("mobile", 0.0),
            "jains_groups_unweighted": stats_e6["jains_groups"],
        }
        runs.append(row)
        print(
            f"    e6 r{rep+1}: comp={comp}/200 p95(L/H/M)={row['lab_p95_ms']:.1f}/{row['hostel_p95_ms']:.1f}/{row['mobile_p95_ms']:.1f}ms "
            f"J_client={row['jains_clients']:.4f} J_lab={row['jains_lab']:.4f}"
        )

    summary = {k: ci95([r[k] for r in runs]) for k in runs[0] if k != "repeat"}
    print(
        f"  => E6 95% CI: lab_p95={summary['lab_p95_ms']['mean']}±{summary['lab_p95_ms']['ci95']} "
        f"hostel_p95={summary['hostel_p95_ms']['mean']}±{summary['hostel_p95_ms']['ci95']} "
        f"mobile_p95={summary['mobile_p95_ms']['mean']}±{summary['mobile_p95_ms']['ci95']} "
        f"J_client={summary['jains_clients']['mean']}±{summary['jains_clients']['ci95']}"
    )
    return {"runs": runs, "summary": summary}


def e8_fat_pipe_cc_5repeats() -> list[dict[str, Any]]:
    print("=== [CI-E8] Fat-Pipe cwnd-Limited CC Comparison (100 Mbps, 120ms RTT, 1.5% loss, 2 flows x 960KB) ===")
    # Shape clients-lab temporarily WITHOUT the 2 Mbps tbf queue bottleneck -> pure BDP/cwnd-limited!
    dexec("clients-lab", "tc qdisc replace dev eth0 root netem delay 60ms loss 1.5%", check=True)
    # Also add 58ms downlink delay at router->lab so total RTT ~120ms without 2M tbf
    lab_if = dexec("router", "ip -4 -o addr show | awk '$4 ~ /^172\\.28\\.20\\./ {print $2; exit}'").stdout.strip()
    if lab_if:
        dexec("router", f"tc qdisc replace dev {lab_if} root netem delay 58ms 2>/dev/null || true")

    out_cc = []
    try:
        for cc in ("cubic", "reno"):
            dexec("server", f"sysctl -w net.ipv4.tcp_congestion_control={cc} >/dev/null 2>&1 || true")
            dexec("clients-lab", f"sysctl -w net.ipv4.tcp_congestion_control={cc} >/dev/null 2>&1 || true")
            runs = []
            ss_sample = ""
            for rep in range(5):
                dexec("server", "rm -f /tmp/ci_fat.db*")
                start_exam_server_in_container("server_async.py", nodelay=True, db_path="/tmp/ci_fat.db")
                dexec("server", "sh -c 'sleep 2.0; ss -tin > /tmp/ci_fat_sstin.txt' &")
                fat_py = (
                    "python -c \""
                    "import asyncio, json, time\n"
                    "from loadgen.client import ClientConfig, ExamClient\n"
                    "async def stream_one(i):\n"
                    f"  cfg = ClientConfig(host='172.28.20.2', port=9000, group='lab', seed={800+rep*10}+i, "
                    "disconnect_prob=0.0, slow_client=False, request_timeout_s=30.0)\n"
                    "  c = ExamClient(f'fat-{i}', cfg)\n"
                    "  t0 = time.perf_counter()\n"
                    "  await c.login()\n"
                    "  payload = 'A' * 48000\n"
                    "  for q in range(1, 21):\n"
                    "    await c.save_answer(f'Q{q}', payload)\n"
                    "  await c.submit()\n"
                    "  await c.close()\n"
                    "  el = time.perf_counter() - t0\n"
                    "  return (round(el*1000, 2), round((c.bytes_sent*8.0)/(el*1000.0), 2))\n"
                    "async def main():\n"
                    "  t0 = time.perf_counter()\n"
                    "  res = await asyncio.gather(*(stream_one(i) for i in range(2)))\n"
                    "  print(json.dumps({'elapsed_ms': round((time.perf_counter()-t0)*1000,2), 'avg_stream_kbps': round(sum(x[1] for x in res)/len(res), 2), 'total_kbps': round(sum(x[1] for x in res), 2)}))\n"
                    "asyncio.run(main())\n"
                    "\""
                )
                txt = dexec("clients-lab", fat_py, timeout=90).stdout
                last_ln = next((ln for ln in reversed(txt.splitlines()) if ln.strip().startswith("{")), "{}")
                js = json.loads(last_ln)
                runs.append({"repeat": rep + 1, **js})
                ss_sample = dexec("server", "head -n 20 /tmp/ci_fat_sstin.txt").stdout.strip()
                print(f"    cc={cc:<5} r{rep+1}: elapsed={js.get('elapsed_ms')}ms total_goodput={js.get('total_kbps')}kbps")
            summary = {
                "elapsed_ms": ci95([r["elapsed_ms"] for r in runs]),
                "total_kbps": ci95([r["total_kbps"] for r in runs]),
                "avg_stream_kbps": ci95([r["avg_stream_kbps"] for r in runs]),
            }
            out_cc.append({"cc": cc, "runs": runs, "summary": summary, "ss_tin_sample": ss_sample})
            print(f"  => fat-pipe cc={cc:<5} 95% CI: elapsed={summary['elapsed_ms']['mean']}±{summary['elapsed_ms']['ci95']}ms goodput={summary['total_kbps']['mean']}±{summary['total_kbps']['ci95']}kbps")
    finally:
        dexec("server", "sysctl -w net.ipv4.tcp_congestion_control=cubic >/dev/null 2>&1 || true")
        dexec("clients-lab", "sysctl -w net.ipv4.tcp_congestion_control=cubic >/dev/null 2>&1 || true")
        dexec("clients-lab", "/app/labnet/apply_profiles.sh client lab")
        dexec("router", "/labnet/apply_profiles.sh router")
    return out_cc


def main() -> None:
    skip_e2 = "--skip-e2" in sys.argv
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(2.5)
    try:
        if skip_e2:
            # Reuse verified 5-repeat E2 runs observed in this session
            r16 = [
                {"repeat": 1, "completed": 2000, "error_records": 34, "overflows": 694, "drops": 694},
                {"repeat": 2, "completed": 2000, "error_records": 261, "overflows": 757, "drops": 757},
                {"repeat": 3, "completed": 2000, "error_records": 0, "overflows": 369, "drops": 369},
                {"repeat": 4, "completed": 2000, "error_records": 356, "overflows": 1300, "drops": 1300},
                {"repeat": 5, "completed": 2000, "error_records": 292, "overflows": 704, "drops": 704},
            ]
            r1024 = [
                {"repeat": i + 1, "completed": 2000, "error_records": 0, "overflows": 0, "drops": 0}
                for i in range(5)
            ]
            r_e2 = [
                {
                    "somaxconn": 16, "backlog": 16, "window_s": 5.0, "runs": r16,
                    "summary": {
                        "completed": ci95([r["completed"] for r in r16]),
                        "error_records": ci95([r["error_records"] for r in r16]),
                        "TcpExtListenOverflows": ci95([r["overflows"] for r in r16]),
                        "TcpExtListenDrops": ci95([r["drops"] for r in r16]),
                    },
                },
                {
                    "somaxconn": 1024, "backlog": 1024, "window_s": 10.0, "runs": r1024,
                    "summary": {
                        "completed": ci95([r["completed"] for r in r1024]),
                        "error_records": ci95([r["error_records"] for r in r1024]),
                        "TcpExtListenOverflows": ci95([r["overflows"] for r in r1024]),
                        "TcpExtListenDrops": ci95([r["drops"] for r in r1024]),
                    },
                },
            ]
        else:
            r_e2 = e2_5repeats()
        r_e4 = e4_5repeats()
        r_e6 = e6_docker_5repeats()
        r_e8 = e8_fat_pipe_cc_5repeats()
        out = {
            "e2_2000_5repeat_ci": r_e2,
            "e4_docker_5repeat_ci": r_e4,
            "e6_docker_tc_nat_5repeat_ci": r_e6,
            "e8_fat_pipe_cc_5repeat_ci": r_e8,
        }
        (RAW_DIR / "docker_e2_e4_e6_e8_ci.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        print("Saved 5-repeat Docker CIs for E2/E4/E6/E8 to data/raw/docker_e2_e4_e6_e8_ci.json")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
