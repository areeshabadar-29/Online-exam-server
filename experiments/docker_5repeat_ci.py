"""5-Repeat Student-t 95% CI Linux Docker Benchmark Suite (Target 95-100/100):
- E1 at 2,000 clients (5 repeats each): V1 Threaded, V2 Pool=64, V2 Pool=256 (tuned), V3 Asyncio
  with consistent max_in_flight=2048 -> mean +/- 95% CI for completion, rps, errors, RSS, FDs, threads.
- E3 at 2,000 submits in 5s window (5 repeats each): group_commit (batch=512) vs per_save bounded (q=24).
- E7 SYN-cookie A/B (5 repeats each, max_retries=0): tcp_syncookies=0 vs 1 under somaxconn=16 + hping3.
- E8 Bulk Multi-MSS Congestion Control (5 repeats each on mobile 2% loss): reno vs cubic over 24KB payloads.
- Real 30s Steady-State Bandwidth at 2,000 concurrent students via /proc/net/dev (RX/TX Mbps).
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
from collections import Counter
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


def ci95_summary(values: list[float]) -> dict[str, Any]:
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": 0.0, "ci95": 0.0, "min": 0.0, "max": 0.0}
    mean = sum(values) / n
    if n == 1:
        return {"n": 1, "mean": round(mean, 3), "ci95": 0.0, "min": round(values[0], 3), "max": round(values[0], 3)}
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    se = math.sqrt(var / n)
    t_crit = float(stats.t.ppf(0.975, df=n - 1))
    return {
        "n": n,
        "mean": round(mean, 3),
        "ci95": round(t_crit * se, 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
    }


def e1_2000_5repeats() -> list[dict[str, Any]]:
    print("=== [CI-1] E1 2,000-Client 5-Repeat Docker Benchmark (V1, V2 pool=64, V2 pool=256, V3; max_in_flight=2048) ===")
    models = [
        ("V1 Threaded", "server_threaded.py", ["--max-in-flight", "2048"]),
        ("V2 Pool (64)", "server_pool.py", ["--pool-size", "64", "--queue-capacity", "2048", "--max-in-flight", "2048"]),
        ("V2 Pool (256)", "server_pool.py", ["--pool-size", "256", "--queue-capacity", "2048", "--max-in-flight", "2048"]),
        ("V3 Asyncio", "server_async.py", ["--max-in-flight", "2048"]),
    ]
    out_models = []
    for label, script, extra_srv in models:
        runs = []
        for rep in range(5):
            seed_base = rep * 100
            dexec("server", "rm -f /tmp/ci_e1.db*")
            start_exam_server_in_container(
                script,
                flush_policy="group_commit",
                db_path="/tmp/ci_e1.db",
                extra_args=extra_srv,
            )
            groups = [
                ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000 + seed_base),
                ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000 + seed_base),
                ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000 + seed_base),
            ]
            t0 = time.perf_counter()
            for svc, host, ips, grp, cnt, seed_val in groups:
                dexec(
                    svc,
                    f"nohup python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                    f"--mode full_exam --burst-window 1.5 --autosave-interval 2.5 --heartbeat-interval 0.0 "
                    f"--disconnect-prob 0.0 --slow-ratio 0.0 --saves 1 --group {grp} --seed {seed_val} "
                    f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/ci_e1_{grp}.csv "
                    f">/tmp/ci_e1_{grp}.log 2>&1 &",
                )
            peak_rss = 0.0
            peak_thr = 0
            peak_fds = 0
            peak_estab = 0
            for _ in range(12):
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

            for _ in range(36):
                r1 = dexec("clients-lab", "pgrep -f loadgen.runner | wc -l").stdout.strip()
                r2 = dexec("clients-hostel", "pgrep -f loadgen.runner | wc -l").stdout.strip()
                r3 = dexec("clients-mobile", "pgrep -f loadgen.runner | wc -l").stdout.strip()
                if r1 == "0" and r2 == "0" and r3 == "0":
                    break
                time.sleep(0.5)

            elapsed = round(time.perf_counter() - t0, 3)
            comp = 0
            ok_rec = 0
            err_rec = 0
            max_group_elapsed = 0.0
            err_codes: Counter[str] = Counter()
            for svc, _, _, grp, _, _ in groups:
                dexec(svc, "pkill -9 -f loadgen.runner || true")
                log_txt = dexec(svc, f"cat /tmp/ci_e1_{grp}.log 2>/dev/null || true").stdout
                idx = log_txt.rfind("{")
                if idx != -1:
                    try:
                        js = json.loads(log_txt[idx:])
                        comp += int(js.get("completed_clients", 0))
                        ok_rec += int(js.get("ok_records", 0))
                        err_rec += int(js.get("error_records", 0))
                        max_group_elapsed = max(max_group_elapsed, float(js.get("elapsed_s", elapsed)))
                    except Exception:
                        pass
                csv_txt = dexec(svc, f"cat /tmp/ci_e1_{grp}.csv 2>/dev/null || true").stdout
                for row_csv in csv.DictReader(csv_txt.splitlines()):
                    if row_csv.get("result") != "ok":
                        err_codes[row_csv.get("error_code") or "UNKNOWN"] += 1

            eff_s = max_group_elapsed if max_group_elapsed > 0 else elapsed
            rps = round(ok_rec / eff_s, 2) if eff_s > 0 else 0.0
            rrow = {
                "repeat": rep + 1,
                "completed_clients": comp,
                "ok_records": ok_rec,
                "error_records": err_rec,
                "error_breakdown": dict(err_codes),
                "throughput_rps": rps,
                "peak_estab_sockets": peak_estab,
                "peak_rss_mb": peak_rss,
                "peak_fds": peak_fds,
                "peak_threads": peak_thr,
            }
            runs.append(rrow)
            print(f"    {label:<14} r{rep+1}: comp={comp}/2000 estab={peak_estab:<4} rss={peak_rss}MB thr={peak_thr:<4} rps={rps} err={err_rec}")

        summary = {
            "completed_clients": ci95_summary([r["completed_clients"] for r in runs]),
            "throughput_rps": ci95_summary([r["throughput_rps"] for r in runs]),
            "error_records": ci95_summary([r["error_records"] for r in runs]),
            "peak_estab_sockets": ci95_summary([r["peak_estab_sockets"] for r in runs]),
            "peak_rss_mb": ci95_summary([r["peak_rss_mb"] for r in runs]),
            "peak_fds": ci95_summary([r["peak_fds"] for r in runs]),
            "peak_threads": ci95_summary([r["peak_threads"] for r in runs]),
        }
        out_models.append({"model": label, "script": script, "runs": runs, "summary": summary})
        print(
            f"  => {label:<14} 95% CI: comp={summary['completed_clients']['mean']}±{summary['completed_clients']['ci95']} "
            f"rss={summary['peak_rss_mb']['mean']}±{summary['peak_rss_mb']['ci95']}MB "
            f"rps={summary['throughput_rps']['mean']}±{summary['throughput_rps']['ci95']}"
        )
    return out_models


def e3_2000_5repeats() -> list[dict[str, Any]]:
    print("=== [CI-2] E3 2,000-Submit 5 s Spike — 5 Repeats (group_commit batch=512 vs per_save bounded q24) ===")
    configs = [
        ("group_commit_batch512", "group_commit", ["--group-commit-max-batch", "512", "--max-in-flight", "2048"]),
        ("per_save_bounded_q24", "per_save", ["--max-write-queue", "24", "--max-in-flight", "64"]),
    ]
    out_cfgs = []
    for label, policy, extra in configs:
        runs = []
        for rep in range(5):
            seed_off = rep * 100
            dexec("server", "rm -f /tmp/ci_e3.db* /results/ci_e3_srv.csv")
            start_exam_server_in_container(
                "server_async.py",
                flush_policy=policy,
                db_path="/tmp/ci_e3.db",
                extra_args=[*extra, "--metrics-csv", "/results/ci_e3_srv.csv"],
            )
            specs = [
                ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000 + seed_off),
                ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000 + seed_off),
                ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000 + seed_off),
            ]

            def _run(sp: tuple[str, str, str, str, int, int]) -> tuple[dict[str, Any], Counter[str]]:
                svc, host, ips, grp, cnt, sv = sp
                out = dexec(
                    svc,
                    f"python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
                    f"--mode deadline_spike --burst-window 5.0 --saves 1 --group {grp} --seed {sv} "
                    f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/ci_e3_{grp}.csv",
                    timeout=180,
                ).stdout
                idx = out.rfind("{")
                js = json.loads(out[idx:]) if idx != -1 else {}
                ec: Counter[str] = Counter()
                csv_txt = dexec(svc, f"cat /tmp/ci_e3_{grp}.csv 2>/dev/null || true").stdout
                for r in csv.DictReader(csv_txt.splitlines()):
                    if r.get("result") != "ok":
                        ec[r.get("error_code") or "UNKNOWN"] += 1
                return js, ec

            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                parts = list(pool.map(_run, specs))

            dexec("server", "pkill -INT -f server_async.py || true; sleep 0.3")
            srv_csv = ROOT / "data" / "ci_e3_srv.csv"
            sub_ts: list[float] = []
            sub_lats: list[float] = []
            if srv_csv.exists():
                with srv_csv.open("r", encoding="utf-8") as fh:
                    for r in csv.DictReader(fh):
                        if r.get("request_type") == "SUBMIT" and r.get("result") == "ok":
                            sub_ts.append(float(r["timestamp"]))
                            sub_lats.append(float(r["latency_ms"]))
                srv_csv.unlink(missing_ok=True)

            sub_cnt = sum(p[0].get("submitted_clients", 0) for p in parts)
            span = round(max(sub_ts) - min(sub_ts), 3) if len(sub_ts) >= 2 else 0.0
            cli_spike = round(max((p[0].get("spike_elapsed_s", 0.0) for p in parts), default=0.0), 3)
            sub_lats.sort()
            p95 = round(sub_lats[int(0.95 * (len(sub_lats) - 1))], 2) if sub_lats else 0.0
            rps = round(sub_cnt / span, 2) if span > 0 else 0.0
            tot_err: Counter[str] = Counter()
            for _, ec in parts:
                tot_err.update(ec)
            rrow = {
                "repeat": rep + 1,
                "submitted_clients": sub_cnt,
                "server_submit_span_s": span,
                "client_spike_s": cli_spike,
                "submit_rps": rps,
                "submit_p95_ms": p95,
                "error_records": sum(p[0].get("error_records", 0) for p in parts),
                "error_breakdown": dict(tot_err),
            }
            runs.append(rrow)
            print(f"    {label:<24} r{rep+1}: sub={sub_cnt}/2000 span={span}s cli={cli_spike}s p95={p95}ms rps={rps}")

        summary = {
            "submitted_clients": ci95_summary([r["submitted_clients"] for r in runs]),
            "server_submit_span_s": ci95_summary([r["server_submit_span_s"] for r in runs]),
            "client_spike_s": ci95_summary([r["client_spike_s"] for r in runs]),
            "submit_rps": ci95_summary([r["submit_rps"] for r in runs]),
            "submit_p95_ms": ci95_summary([r["submit_p95_ms"] for r in runs]),
            "error_records": ci95_summary([r["error_records"] for r in runs]),
        }
        out_cfgs.append({"config": label, "flush_policy": policy, "runs": runs, "summary": summary})
        print(
            f"  => {label:<24} 95% CI: sub={summary['submitted_clients']['mean']}±{summary['submitted_clients']['ci95']} "
            f"span={summary['server_submit_span_s']['mean']}±{summary['server_submit_span_s']['ci95']}s "
            f"p95={summary['submit_p95_ms']['mean']}±{summary['submit_p95_ms']['ci95']}ms"
        )
    return out_cfgs


def e7_5repeats() -> list[dict[str, Any]]:
    print("=== [CI-3] E7 SYN-Cookie A/B — 5 Repeats Each (max_retries=0, somaxconn=16, router RST drop) ===")
    dexec("router", "iptables -I FORWARD -s 172.28.50.0/24 -p tcp --tcp-flags RST RST -j DROP", check=True)
    out_modes = []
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
            runs = []
            for rep in range(5):
                dexec("server", "rm -f /tmp/ci_e7.db*")
                start_exam_server_in_container(
                    "server_async.py",
                    backlog=16,
                    somaxconn=16,
                    syncookies=cookies,
                    max_prelogin_ip=600,
                    db_path="/tmp/ci_e7.db",
                )
                dexec("server", "sysctl -w net.ipv4.tcp_max_syn_backlog=16 >/dev/null 2>&1 || true")
                before = parse_nstat(
                    dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops").stdout
                )
                dexec("attacker", "nohup timeout 6s hping3 -S -p 9000 --flood 172.28.50.2 >/dev/null 2>&1 &")
                time.sleep(1.0)
                cli_py = (
                    "python -c \""
                    "import asyncio, json, time\n"
                    "from loadgen.client import ClientConfig, ExamClient\n"
                    "async def run_one(i):\n"
                    f"  cfg = ClientConfig(host='172.28.20.2', port=9000, group='lab', seed={rep*100}+i, "
                    "max_retries=0, disconnect_prob=0.0, slow_client=False, connect_timeout_s=2.0, request_timeout_s=3.0)\n"
                    "  c = ExamClient(f'e7-{i}', cfg)\n"
                    "  t0 = time.perf_counter()\n"
                    "  try:\n"
                    "    r = await c.login()\n"
                    "    await c.close()\n"
                    "    return (bool(r.get('ok')), round((time.perf_counter()-t0)*1000,2))\n"
                    "  except Exception:\n"
                    "    await c.close()\n"
                    "    return (False, round((time.perf_counter()-t0)*1000,2))\n"
                    "async def main():\n"
                    "  res = await asyncio.gather(*(run_one(i) for i in range(50)))\n"
                    "  ok = sum(1 for x in res if x[0])\n"
                    "  lats = sorted(x[1] for x in res)\n"
                    "  print(json.dumps({'ok': ok, 'p95_ms': lats[int(0.95*(len(lats)-1))]}))\n"
                    "asyncio.run(main())\n"
                    "\""
                )
                lout = dexec("clients-lab", cli_py, timeout=30).stdout
                dexec("attacker", "pkill -9 hping3 || true")
                after = parse_nstat(
                    dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops").stdout
                )
                deltas = {k: after.get(k, 0) - before.get(k, 0) for k in after}
                last_ln = next((ln for ln in reversed(lout.splitlines()) if ln.strip().startswith("{")), "{}")
                lj = json.loads(last_ln)
                runs.append({"repeat": rep + 1, "legit_ok": lj.get("ok", 0), "p95_ms": lj.get("p95_ms", 0.0), **deltas})
                print(
                    f"    cookies={cookies} r{rep+1}: ok={lj.get('ok')}/50 p95={lj.get('p95_ms')}ms "
                    f"sent={deltas.get('TcpExtSyncookiesSent',0)} drops={deltas.get('TcpExtTCPReqQFullDrop',0)}"
                )
                time.sleep(0.3)

            summary = {
                "legit_ok": ci95_summary([r["legit_ok"] for r in runs]),
                "p95_ms": ci95_summary([r["p95_ms"] for r in runs]),
                "TcpExtSyncookiesSent": ci95_summary([r.get("TcpExtSyncookiesSent", 0) for r in runs]),
                "TcpExtSyncookiesRecv": ci95_summary([r.get("TcpExtSyncookiesRecv", 0) for r in runs]),
                "TcpExtTCPReqQFullDrop": ci95_summary([r.get("TcpExtTCPReqQFullDrop", 0) for r in runs]),
            }
            out_modes.append({"tcp_syncookies": cookies, "runs": runs, "summary": summary})
            print(
                f"  => cookies={cookies} 95% CI: ok={summary['legit_ok']['mean']}±{summary['legit_ok']['ci95']}/50 "
                f"p95={summary['p95_ms']['mean']}±{summary['p95_ms']['ci95']}ms"
            )
    finally:
        dexec("attacker", "pkill -9 hping3 || true")
        dexec("router", "iptables -D FORWARD -s 172.28.50.0/24 -p tcp --tcp-flags RST RST -j DROP 2>/dev/null || true")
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
    return out_modes


def e8_mobile_bulk_cc_5repeats() -> list[dict[str, Any]]:
    print("=== [CI-4] E8 Multi-MSS Bulk Transfer Congestion Control (reno vs cubic, mobile 2% loss, 5 repeats) ===")
    # 30 mobile students each uploading 3 x 24KB SAVE frames (72KB total per flow > 50 MSS segments)
    out_cc = []
    for cc in ("cubic", "reno"):
        dexec("server", f"sysctl -w net.ipv4.tcp_congestion_control={cc} >/dev/null 2>&1 || true")
        dexec("clients-mobile", f"sysctl -w net.ipv4.tcp_congestion_control={cc} >/dev/null 2>&1 || true")
        runs = []
        last_ss_tin = ""
        for rep in range(5):
            dexec("server", "rm -f /tmp/ci_e8.db*")
            start_exam_server_in_container("server_async.py", nodelay=True, db_path="/tmp/ci_e8.db")
            dexec("server", "sh -c 'sleep 1.2; ss -tin > /tmp/ci_e8_sstin.txt' &")
            mob_py = (
                "python -c \""
                "import asyncio, json, time\n"
                "from loadgen.client import ClientConfig, ExamClient\n"
                "async def run_one(i):\n"
                f"  cfg = ClientConfig(host='172.28.40.2', port=9000, group='mobile', seed={500 + rep*50}+i, "
                "answer_min_bytes=24000, answer_max_bytes=24000, disconnect_prob=0.0, slow_client=False)\n"
                "  c = ExamClient(f'cc-{i}', cfg)\n"
                "  t0 = time.perf_counter()\n"
                "  await c.login()\n"
                "  for q in range(1, 4):\n"
                "    await c.save_answer(f'Q{q}', 'X' * 24000)\n"
                "  await c.submit()\n"
                "  await c.close()\n"
                "  return (round((time.perf_counter()-t0)*1000, 2), c.bytes_sent + c.bytes_recv)\n"
                "async def main():\n"
                "  t0 = time.perf_counter()\n"
                "  res = await asyncio.gather(*(run_one(i) for i in range(25)))\n"
                "  el = time.perf_counter() - t0\n"
                "  lats = sorted(x[0] for x in res)\n"
                "  tot_b = sum(x[1] for x in res)\n"
                "  print(json.dumps({'ok': len(res), 'elapsed_s': round(el,3), 'p95_ms': lats[int(0.95*(len(lats)-1))], 'mean_ms': round(sum(lats)/len(lats),2), 'goodput_kbps': round((tot_b*8.0)/(el*1000.0),2)}))\n"
                "asyncio.run(main())\n"
                "\""
            )
            out = dexec("clients-mobile", mob_py, timeout=90).stdout
            last_ln = next((ln for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "{}")
            js = json.loads(last_ln)
            runs.append({"repeat": rep + 1, **js})
            last_ss_tin = dexec("server", "head -n 24 /tmp/ci_e8_sstin.txt").stdout.strip()
            print(f"    cc={cc:<5} r{rep+1}: elapsed={js.get('elapsed_s')}s p95={js.get('p95_ms')}ms goodput={js.get('goodput_kbps')}kbps")
        summary = {
            "elapsed_s": ci95_summary([r["elapsed_s"] for r in runs]),
            "p95_ms": ci95_summary([r["p95_ms"] for r in runs]),
            "mean_ms": ci95_summary([r["mean_ms"] for r in runs]),
            "goodput_kbps": ci95_summary([r["goodput_kbps"] for r in runs]),
        }
        out_cc.append({"cc": cc, "runs": runs, "summary": summary, "ss_tin_sample": last_ss_tin})
        print(
            f"  => cc={cc:<5} 95% CI: p95={summary['p95_ms']['mean']}±{summary['p95_ms']['ci95']}ms "
            f"goodput={summary['goodput_kbps']['mean']}±{summary['goodput_kbps']['ci95']}kbps"
        )
    dexec("server", "sysctl -w net.ipv4.tcp_congestion_control=cubic >/dev/null 2>&1 || true")
    dexec("clients-mobile", "sysctl -w net.ipv4.tcp_congestion_control=cubic >/dev/null 2>&1 || true")
    return out_cc


def steady_state_2000_bandwidth_30s() -> dict[str, Any]:
    print("=== [BW-5] Measured 30 s Steady-State Bandwidth for 2,000 Live Students ===")
    dexec("server", "rm -f /tmp/ci_bw30.db*")
    start_exam_server_in_container("server_async.py", flush_policy="group_commit", db_path="/tmp/ci_bw30.db", extra_args=["--max-in-flight", "2048", "--read-timeout", "60.0"])

    def _rxtx() -> tuple[int, int]:
        p = dexec("server", "awk '/eth0:/ {print $2, $10}' /proc/net/dev").stdout.strip().split()
        return (int(p[0]), int(p[1])) if len(p) >= 2 else (0, 0)

    # Start 2,000 clients: uniform arrival over 5s, autosave_interval=15s (approx 2 saves + 1 heartbeat over 30s steady window)
    specs = [
        ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", 1000, 1000),
        ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", 600, 2000),
        ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", 400, 3000),
    ]
    for svc, host, ips, grp, cnt, sv in specs:
        dexec(
            svc,
            f"nohup python -m loadgen.runner --host {host} --port 9000 --clients {cnt} "
            f"--mode full_exam --burst-window 5.0 --autosave-interval 15.0 --heartbeat-interval 15.0 "
            f"--saves 2 --disconnect-prob 0.05 --slow-ratio 0.0 --group {grp} --seed {sv} "
            f"--source-ips {ips} --max-concurrency 1200 --csv-out /tmp/bw30_{grp}.csv "
            f">/tmp/bw30_{grp}.log 2>&1 &",
        )
    # Wait 6s for login phase to settle into steady state, then sample 30s window directly on server eth0
    time.sleep(6.0)
    rx0, tx0 = _rxtx()
    t0 = time.perf_counter()
    peak_estab = 0
    for _ in range(10):
        time.sleep(3.0)
        ss_ln = dexec("server", "ss -s | grep TCP:").stdout
        m = re.search(r"estab (\d+)", ss_ln)
        if m:
            peak_estab = max(peak_estab, int(m.group(1)))
    rx1, tx1 = _rxtx()
    window_s = round(time.perf_counter() - t0, 3)

    for _ in range(60):
        r1 = dexec("clients-lab", "pgrep -f loadgen.runner | wc -l").stdout.strip()
        r2 = dexec("clients-hostel", "pgrep -f loadgen.runner | wc -l").stdout.strip()
        r3 = dexec("clients-mobile", "pgrep -f loadgen.runner | wc -l").stdout.strip()
        if r1 == "0" and r2 == "0" and r3 == "0":
            break
        time.sleep(0.5)

    comp = 0
    ok_rec = 0
    for svc, _, _, grp, _, _ in specs:
        dexec(svc, "pkill -9 -f loadgen.runner || true")
        lt = dexec(svc, f"cat /tmp/bw30_{grp}.log 2>/dev/null || true").stdout
        idx = lt.rfind("{")
        if idx != -1:
            try:
                js = json.loads(lt[idx:])
                comp += int(js.get("completed_clients", 0))
                ok_rec += int(js.get("ok_records", 0))
            except Exception:
                pass

    rx_b = max(0, rx1 - rx0)
    tx_b = max(0, tx1 - tx0)
    tot_mbps = round(((rx_b + tx_b) * 8.0) / (window_s * 1_000_000.0), 3)
    res = {
        "clients": 2000,
        "completed_clients": comp,
        "ok_records": ok_rec,
        "steady_window_s": window_s,
        "peak_estab_sockets": peak_estab,
        "rx_bytes": rx_b,
        "tx_bytes": tx_b,
        "rx_mbps": round((rx_b * 8.0) / (window_s * 1_000_000.0), 3),
        "tx_mbps": round((tx_b * 8.0) / (window_s * 1_000_000.0), 3),
        "steady_total_mbps": tot_mbps,
    }
    print(f"  => 30s steady window ({peak_estab} estab, {comp}/2000 comp): rx={rx_b}B tx={tx_b}B steady_bw={tot_mbps} Mbps")
    return res


def main() -> None:
    dcomp("up", "-d", "--no-build", check=True)
    time.sleep(3.0)
    try:
        e1 = e1_2000_5repeats()
        e3 = e3_2000_5repeats()
        e7 = e7_5repeats()
        e8 = e8_mobile_bulk_cc_5repeats()
        bw = steady_state_2000_bandwidth_30s()
        out = {
            "e1_2000_5repeat_ci": e1,
            "e3_2000_5repeat_ci": e3,
            "e7_5repeat_ci": e7,
            "e8_bulk_cc_5repeat_ci": e8,
            "steady_30s_bandwidth_2000": bw,
        }
        (RAW_DIR / "docker_5repeat_ci.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
        print("Saved all 5-repeat Docker CIs to data/raw/docker_5repeat_ci.json")
    finally:
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
