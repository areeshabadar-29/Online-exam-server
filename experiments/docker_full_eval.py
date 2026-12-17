"""Full Linux Docker Evaluation Orchestrator (Phases 2 & 3):
Runs 500-2000 client E1-E8 benchmarks, hping3 SYN flood, nstat/ss captures, and tcpdump pcaps
inside the isolated labnet/ Docker Compose topology.
"""

from __future__ import annotations

import argparse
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
COMPOSE_FILE = ROOT / "labnet" / "docker-compose.yml"
RAW_DIR = ROOT / "data" / "raw"
PCAP_DIR = ROOT / "data" / "pcaps"


def _find_docker() -> str:
    candidates = [
        r"C:\Users\HP\AppData\Local\Programs\DockerDesktop\resources\bin\docker.exe",
        r"C:\Program Files\Docker\Docker\resources\bin\docker.exe",
        "docker",
    ]
    for c in candidates:
        if c != "docker" and not Path(c).exists():
            continue
        try:
            res = subprocess.run([c, "--version"], capture_output=True, text=True, timeout=15)
            if res.returncode == 0:
                return c
        except OSError:
            continue
    raise RuntimeError("docker CLI not found")


DOCKER = _find_docker()


def dcomp(*args: str, check: bool = True, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    cmd = [DOCKER, "compose", "-f", str(COMPOSE_FILE), *args]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"Command {cmd} failed ({res.returncode}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
    return res


def dexec(service: str, sh_cmd: str, *, check: bool = False, timeout: int = 240) -> subprocess.CompletedProcess[str]:
    return dcomp("exec", "-T", service, "sh", "-c", sh_cmd, check=check, timeout=timeout)


def start_exam_server_in_container(
    script: str = "server_async.py",
    *,
    flush_policy: str = "group_commit",
    backlog: int = 1024,
    somaxconn: int = 1024,
    syncookies: int = 1,
    max_conns: int = 3000,
    max_prelogin_ip: int = 3000,
    prelogin_timeout: float = 5.0,
    nodelay: bool = True,
    recv_buf: int | None = None,
    send_buf: int | None = None,
    db_path: str = "/data/exam_eval.db",
    extra_args: list[str] | None = None,
) -> int:
    """Stop any running server python process in exam-server, tune sysctls, and launch server."""
    dexec("server", "pkill -9 -f 'server_.*.py' || true; sleep 0.2")
    dexec(
        "server",
        f"sysctl -w net.core.somaxconn={somaxconn} net.ipv4.tcp_max_syn_backlog={max(1024, somaxconn*2)} "
        f"net.ipv4.tcp_syncookies={syncookies} >/dev/null 2>&1 || true",
    )
    args = [
        "python", script,
        "--host", "0.0.0.0",
        "--port", "9000",
        "--db", db_path,
        "--flush-policy", flush_policy,
        "--backlog", str(backlog),
        "--max-conns", str(max_conns),
        "--max-prelogin-per-ip", str(max_prelogin_ip),
        "--login-rate-per-ip", "20000",
        "--max-in-flight", "1024",
        "--prelogin-timeout", str(prelogin_timeout),
        "--metrics-csv", "/results/server_metrics_docker.csv",
    ]
    if not nodelay:
        args.append("--no-nodelay")
    if recv_buf:
        args.extend(["--recv-buf", str(recv_buf)])
    if send_buf:
        args.extend(["--send-buf", str(send_buf)])
    if extra_args:
        args.extend(extra_args)

    cmd_str = "ulimit -n 65535 2>/dev/null || true; nohup " + " ".join(args) + " >/tmp/srv.log 2>&1 &"
    dexec("server", cmd_str, check=True)
    # Wait until port 9000 is listening
    for _ in range(40):
        chk = dexec("server", "ss -ltn | grep -q ':9000 '")
        if chk.returncode == 0:
            break
        time.sleep(0.15)
    pid_out = dexec("server", "pgrep -n -f 'server_.*.py'").stdout.strip()
    return int(pid_out) if pid_out.isdigit() else 0


def parse_nstat(text: str) -> dict[str, int]:
    res: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            res[parts[0]] = int(parts[1])
    return res


def sample_server_resources(pid: int) -> dict[str, Any]:
    out = dexec(
        "server",
        f"grep -E 'VmRSS|Threads' /proc/{pid}/status 2>/dev/null || true; "
        f"echo FDS:$(ls /proc/{pid}/fd 2>/dev/null | wc -l); "
        "ss -s",
    ).stdout
    rss_kb = 0
    threads = 0
    fds = 0
    for line in out.splitlines():
        if line.startswith("VmRSS:"):
            m = re.search(r"(\d+)", line)
            if m:
                rss_kb = int(m.group(1))
        elif line.startswith("Threads:"):
            m = re.search(r"(\d+)", line)
            if m:
                threads = int(m.group(1))
        elif line.startswith("FDS:"):
            fds = int(line.split(":")[1].strip() or 0)
    return {
        "rss_mb": round(rss_kb / 1024.0, 2),
        "threads": threads,
        "fds": fds,
        "ss_s": out.split("FDS:")[1].split("\n", 1)[1].strip() if "FDS:" in out else "",
    }


def run_distributed_load(
    total_clients: int,
    *,
    mode: str = "full_exam",
    burst_window: float = 5.0,
    saves: int = 2,
    disconnect_prob: float = 0.0,
    slow_ratio: float = 0.0,
    nodelay: bool = True,
    recv_buf: int | None = None,
    send_buf: int | None = None,
    arrival_mode: str = "uniform",
    max_conc: int = 600,
    tag: str = "run",
) -> dict[str, Any]:
    """Spread total_clients across clients-lab (50%), clients-hostel (30%), clients-mobile (20%)
    using 3 source IP aliases per container to avoid ephemeral port exhaustion."""
    n_lab = max(1, round(total_clients * 0.5))
    n_hostel = max(1, round(total_clients * 0.3))
    n_mobile = max(1, total_clients - n_lab - n_hostel)
    if total_clients < 3:
        n_lab, n_hostel, n_mobile = total_clients, 0, 0

    specs = [
        ("clients-lab", "172.28.20.2", "172.28.20.10,172.28.20.11,172.28.20.12", "lab", n_lab, 1000),
        ("clients-hostel", "172.28.30.2", "172.28.30.10,172.28.30.11,172.28.30.12", "hostel", n_hostel, 2000),
        ("clients-mobile", "172.28.40.2", "172.28.40.10,172.28.40.11,172.28.40.12", "mobile", n_mobile, 3000),
    ]

    def _run_svc(spec: tuple[str, str, str, str, int, int]) -> dict[str, Any]:
        svc, host, src_ips, grp, cnt, seed_val = spec
        if cnt <= 0:
            return {"clients": 0, "completed_clients": 0, "submitted_clients": 0, "ok_records": 0, "error_records": 0}
        flags = [
            "python", "-m", "loadgen.runner",
            "--host", host,
            "--port", "9000",
            "--clients", str(cnt),
            "--mode", mode,
            "--arrival-mode", arrival_mode,
            "--burst-window", str(burst_window),
            "--group", grp,
            "--seed", str(seed_val),
            "--source-ips", src_ips,
            "--saves", str(saves),
            "--disconnect-prob", str(disconnect_prob),
            "--slow-ratio", str(slow_ratio),
            "--max-concurrency", str(min(max_conc, cnt)),
            "--csv-out", f"/tmp/{tag}_{grp}.csv",
        ]
        if not nodelay:
            flags.append("--no-nodelay")
        if recv_buf:
            flags.extend(["--recv-buf", str(recv_buf)])
        if send_buf:
            flags.extend(["--send-buf", str(send_buf)])
        res = dexec(svc, " ".join(flags), timeout=300)
        # Extract trailing JSON block
        txt = res.stdout.strip()
        idx = txt.rfind("{")
        if idx == -1:
            return {
                "clients": cnt,
                "completed_clients": 0,
                "submitted_clients": 0,
                "ok_records": 0,
                "error_records": cnt,
                "stderr": res.stderr[-300:],
            }
        return json.loads(txt[idx:])

    t0 = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        parts = list(pool.map(_run_svc, specs))
    elapsed = round(time.perf_counter() - t0, 3)

    completed = sum(p.get("completed_clients", 0) for p in parts)
    submitted = sum(p.get("submitted_clients", 0) for p in parts)
    ok_rec = sum(p.get("ok_records", 0) for p in parts)
    err_rec = sum(p.get("error_records", 0) for p in parts)
    return {
        "total_clients": total_clients,
        "completed_clients": completed,
        "submitted_clients": submitted,
        "failed_clients": total_clients - completed,
        "ok_records": ok_rec,
        "error_records": err_rec,
        "elapsed_s": elapsed,
        "throughput_rps": round(ok_rec / elapsed, 2) if elapsed > 0 else 0.0,
        "by_group": parts,
    }


def phase2_env_and_profiles() -> dict[str, Any]:
    print("=== [Phase 2.1] Linux Kernel Env & tc/iperf3 Profile Verification ===")
    srv_info = dexec(
        "server",
        "uname -a; "
        "sysctl net.core.somaxconn net.ipv4.tcp_max_syn_backlog net.ipv4.tcp_syncookies "
        "net.ipv4.tcp_keepalive_time net.ipv4.tcp_keepalive_intvl net.ipv4.tcp_keepalive_probes "
        "net.ipv4.tcp_fin_timeout net.ipv4.tcp_congestion_control; "
        "sysctl net.ipv4.tcp_available_congestion_control 2>/dev/null || true",
    ).stdout

    ping_out = {}
    iperf_out = {}
    for svc, target in (("clients-lab", "172.28.20.2"), ("clients-hostel", "172.28.30.2"), ("clients-mobile", "172.28.40.2")):
        ping_out[svc] = dexec(svc, f"ping -c 6 -i 0.2 {target}").stdout
        dexec("server", "pkill -9 iperf3 || true; iperf3 -s -1 -D -p 5201")
        time.sleep(0.3)
        iperf_out[svc] = dexec(svc, f"iperf3 -c {target} -p 5201 -t 3").stdout

    report = ["=== Linux Docker Environment & Path Profile Verification ===", srv_info]
    for svc in ping_out:
        report.append(f"\n--- {svc} ping ---\n{ping_out[svc]}")
        report.append(f"\n--- {svc} iperf3 ---\n{iperf_out[svc]}")
    (RAW_DIR / "profile_verification.txt").write_text("\n".join(report), encoding="utf-8")
    return {"kernel_info": srv_info}


def phase2_e1_scale() -> list[dict[str, Any]]:
    print("=== [Phase 2.2] E1 Concurrency Scaling (100, 500, 1000, 2000 clients in Docker) ===")
    results: list[dict[str, Any]] = []
    # Test V3 up to 2000, V2 up to 1000, V1 up to 1000 (to observe V1/V2 breakdown vs V3)
    plan = [
        ("server_threaded.py", [100, 500, 1000]),
        ("server_pool.py", [100, 500, 1000]),
        ("server_async.py", [100, 500, 1000, 2000]),
    ]
    for script, counts in plan:
        for n in counts:
            extra = ["--pool-size", "64", "--queue-capacity", "1024"] if script == "server_pool.py" else None
            pid = start_exam_server_in_container(
                script,
                flush_policy="group_commit",
                db_path=f"/tmp/e1_{script}_{n}.db",
                extra_args=extra,
            )
            res = run_distributed_load(
                n,
                mode="persistent",
                burst_window=max(2.0, n / 200.0),
                saves=2,
                tag=f"e1_{script}_{n}",
            )
            rusage = sample_server_resources(pid)
            row = {"server": script, "clients": n, **res, **rusage}
            results.append(row)
            print(
                f"  {script:<18} n={n:<4} ok={row['completed_clients']}/{n} "
                f"rps={row['throughput_rps']:<8} rss={row['rss_mb']}MB "
                f"fds={row['fds']} threads={row['threads']}"
            )
    (RAW_DIR / "docker_e1_scale.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    return results


def phase2_e2_burst_and_syn_pcap() -> dict[str, Any]:
    print("=== [Phase 2.3] E2 2,000-Login Start Burst, somaxconn/backlog Sweep & SYN Retransmission pcap ===")
    sweeps = []
    for somax, backlog, win in [(16, 16, 5.0), (128, 128, 10.0), (1024, 1024, 10.0), (1024, 1024, 60.0)]:
        dexec("server", "rm -f /tmp/e2.db*")
        pid = start_exam_server_in_container(
            "server_async.py",
            backlog=backlog,
            somaxconn=somax,
            db_path="/tmp/e2.db",
        )
        before_nstat = parse_nstat(dexec("server", "nstat -az TcpExtListenOverflows TcpExtListenDrops TcpExtTCPReqQFullDrop").stdout)
        dexec("server", "ss -ltn > /tmp/e2_ss_ltn_before.txt")
        res = run_distributed_load(
            2000,
            mode="login_burst",
            burst_window=win,
            saves=0,
            max_conc=800,
            tag=f"e2_s{somax}_b{backlog}_w{int(win)}",
        )
        after_nstat = parse_nstat(dexec("server", "nstat -az TcpExtListenOverflows TcpExtListenDrops TcpExtTCPReqQFullDrop").stdout)
        ss_ltn = dexec("server", "ss -ltn").stdout
        sockstat = dexec("server", "cat /proc/net/sockstat").stdout
        deltas = {k: after_nstat.get(k, 0) - before_nstat.get(k, 0) for k in after_nstat}
        entry = {
            "somaxconn": somax,
            "backlog": backlog,
            "window_s": win,
            **res,
            "nstat_deltas": deltas,
            "ss_ltn": ss_ltn.strip(),
            "sockstat": sockstat.strip(),
        }
        sweeps.append(entry)
        print(
            f"  somax={somax:<4} backlog={backlog:<4} win={win:<4}s "
            f"completed={res['completed_clients']}/2000 nstat_delta={deltas}"
        )

    # Targeted SYN-retransmission pcap (1s, 3s, 7s steps) using temporary 35% netem drop on clients-lab
    print("  Capturing e2_syn_retrans.pcap (temporary 35% SYN drop)...")
    dexec("server", "nohup tcpdump -i eth0 -nn -w /results/pcaps/e2_syn_retrans.pcap 'tcp[tcpflags] & tcp-syn != 0' >/tmp/td_e2.log 2>&1 &")
    dexec("clients-lab", "tc qdisc replace dev eth0 root netem delay 5ms loss 35%")
    time.sleep(0.3)
    dexec(
        "clients-lab",
        "python -c \"import socket, time; "
        "for i in range(15): "
        "  try: s=socket.create_connection(('172.28.20.2', 9000), timeout=8.0); s.close() "
        "  except Exception: pass\" >/dev/null 2>&1",
    )
    time.sleep(0.5)
    dexec("clients-lab", "/app/labnet/apply_profiles.sh client lab")
    dexec("server", "pkill -INT tcpdump || true; sleep 0.4")
    pcap_summary = dexec("server", "tcpdump -r /results/pcaps/e2_syn_retrans.pcap -nn -tt 2>/dev/null | head -n 40").stdout

    payload = {"sweeps": sweeps, "syn_pcap_head": pcap_summary}
    (RAW_DIR / "docker_e2_burst.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def phase2_e3_e5_scale() -> dict[str, Any]:
    print("=== [Phase 2.4] E3 2,000-Submit Spike & E5 SIGKILL Crash Recovery in Docker ===")
    e3_rows = []
    for policy in ("per_save", "group_commit"):
        dexec("server", "rm -f /tmp/e3.db*")
        start_exam_server_in_container("server_async.py", flush_policy=policy, db_path="/tmp/e3.db")
        res = run_distributed_load(
            2000,
            mode="deadline_spike",
            burst_window=5.0,
            saves=1,
            max_conc=700,
            tag=f"e3_{policy}",
        )
        row = {"flush_policy": policy, **res}
        e3_rows.append(row)
        print(f"  E3 {policy:<12} submitted={res['submitted_clients']}/2000 elapsed={res['elapsed_s']}s rps={res['throughput_rps']}")

    # E5: 500 clients save answers -> SIGKILL server -> restart -> RESUME verify 0 loss
    dexec("server", "rm -f /tmp/e5_docker.db*")
    pid = start_exam_server_in_container("server_async.py", flush_policy="group_commit", db_path="/tmp/e5_docker.db")
    # Save answers from clients-lab and retain tokens
    e5_script = (
        "python -c \""
        "import json, socket, sys\n"
        "from protocol import read_frame, write_frame\n"
        "tokens = []\n"
        "for i in range(200):\n"
        "  with socket.create_connection(('172.28.20.2', 9000), timeout=5.0) as s:\n"
        "    write_frame(s, {'type':'LOGIN','seq':1,'student_id':f'e5-{i}','exam_id':'E5'})\n"
        "    r = read_frame(s)\n"
        "    tok = r['token']\n"
        "    for q in ('Q1','Q2','Q3'):\n"
        "      write_frame(s, {'type':'SAVE','seq':2 if q=='Q1' else (3 if q=='Q2' else 4),'token':tok,'question_id':q,'answer':'B'})\n"
        "      assert read_frame(s)['ok']\n"
        "    tokens.append(tok)\n"
        "open('/tmp/e5_tokens.json','w').write(json.dumps(tokens))\n"
        "print('ACKED_600')\n"
        "\""
    )
    pre = dexec("clients-lab", e5_script, timeout=120).stdout.strip()
    t_crash = time.perf_counter()
    dexec("server", f"kill -9 {pid} || pkill -9 -f 'server_async.py'")
    start_exam_server_in_container("server_async.py", flush_policy="group_commit", db_path="/tmp/e5_docker.db")
    rec_ms = round((time.perf_counter() - t_crash) * 1000.0, 2)
    verify_script = (
        "python -c \""
        "import json, socket\n"
        "from protocol import read_frame, write_frame\n"
        "tokens = json.load(open('/tmp/e5_tokens.json'))\n"
        "lost = 0\n"
        "for tok in tokens:\n"
        "  with socket.create_connection(('172.28.20.2', 9000), timeout=5.0) as s:\n"
        "    write_frame(s, {'type':'RESUME','seq':10,'token':tok})\n"
        "    r = read_frame(s)\n"
        "    if not r or set(r['saved_questions'].keys()) != {'Q1','Q2','Q3'}:\n"
        "      lost += 1\n"
        "print(f'RECOVERED={len(tokens)-lost}/{len(tokens)} LOST={lost}')\n"
        "\""
    )
    post = dexec("clients-lab", verify_script, timeout=120).stdout.strip()
    e5_res = {"pre_crash": pre, "post_crash": post, "recovery_ms": rec_ms}
    print(f"  E5 Docker SIGKILL -> Restart ({rec_ms} ms): {post}")
    payload = {"e3_2000": e3_rows, "e5_docker": e5_res}
    (RAW_DIR / "docker_e3_e5.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def phase2_e4_e6_e8_captures() -> dict[str, Any]:
    print("=== [Phase 2.5] E4, E6, E8 Linux Captures (ss -ti, ss -tm, ss -s, tcpdump pcaps) ===")
    start_exam_server_in_container("server_async.py", flush_policy="group_commit", db_path="/tmp/e4_e6_e8.db")

    # E4: TIME_WAIT capture + tcp_fin_timeout test
    dexec("server", "nohup tcpdump -i eth0 -nn -w /results/pcaps/e4_time_wait.pcap 'tcp port 9000' >/dev/null 2>&1 &")
    dexec("clients-lab", "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 40 --mode per_request --saves 4 --close-mode client --csv-out /tmp/e4_c.csv >/dev/null")
    ss_client_close = dexec("server", "ss -s").stdout
    dexec("clients-lab", "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 40 --mode per_request --saves 4 --close-mode server --csv-out /tmp/e4_s.csv >/dev/null")
    ss_server_close = dexec("server", "ss -s").stdout
    dexec("server", "pkill -INT tcpdump || true; sleep 0.3")
    fin_test = dexec("server", "sysctl -w net.ipv4.tcp_fin_timeout=15 2>&1 || true; sysctl net.ipv4.tcp_fin_timeout 2>&1 || true").stdout

    # E6: Mobile 2% loss + ss -ti cwnd/rtt/rto capture
    dexec("server", "nohup tcpdump -i eth0 -nn -w /results/pcaps/e6_mobile_loss.pcap 'tcp port 9000' >/dev/null 2>&1 &")
    dexec("server", "sh -c 'for i in 1 2 3 4 5; do ss -tin >> /tmp/e6_ss_ti.txt; sleep 0.4; done' &")
    dexec("clients-mobile", "python -m loadgen.runner --host 172.28.40.2 --port 9000 --clients 40 --mode full_exam --saves 5 --burst-window 1.5 --csv-out /tmp/e6_m.csv >/dev/null")
    dexec("server", "pkill -INT tcpdump || true; sleep 0.3")
    ss_ti_sample = dexec("server", "head -n 45 /tmp/e6_ss_ti.txt").stdout

    # E8: Nagle on vs off pcaps + ss -tm buffer info
    start_exam_server_in_container("server_async.py", nodelay=True, db_path="/tmp/e8_on.db")
    dexec("server", "nohup tcpdump -i eth0 -nn -w /results/pcaps/e8_nodelay_on.pcap 'tcp port 9000' >/dev/null 2>&1 &")
    dexec("server", "sh -c 'sleep 0.6; ss -tm > /tmp/e8_ss_tm.txt' &")
    e8_on = dexec("clients-hostel", "python -m loadgen.runner --host 172.28.30.2 --port 9000 --clients 30 --mode persistent --saves 4 --csv-out /tmp/e8_on.csv").stdout
    dexec("server", "pkill -INT tcpdump || true; sleep 0.3")

    start_exam_server_in_container("server_async.py", nodelay=False, db_path="/tmp/e8_off.db")
    dexec("server", "nohup tcpdump -i eth0 -nn -w /results/pcaps/e8_nodelay_off.pcap 'tcp port 9000' >/dev/null 2>&1 &")
    e8_off = dexec("clients-hostel", "python -m loadgen.runner --host 172.28.30.2 --port 9000 --clients 30 --mode persistent --saves 4 --no-nodelay --csv-out /tmp/e8_off.csv").stdout
    dexec("server", "pkill -INT tcpdump || true; sleep 0.3")

    ss_tm_sample = dexec("server", "head -n 40 /tmp/e8_ss_tm.txt").stdout
    cc_avail = dexec("server", "sysctl net.ipv4.tcp_available_congestion_control 2>&1 || true").stdout

    payload = {
        "e4_ss_client_close": ss_client_close,
        "e4_ss_server_close": ss_server_close,
        "e4_tcp_fin_timeout": fin_test,
        "e6_ss_ti_sample": ss_ti_sample,
        "e8_ss_tm_sample": ss_tm_sample,
        "e8_available_cc": cc_avail,
        "e8_nodelay_on_summary": e8_on[e8_on.rfind("{"):] if "{" in e8_on else e8_on,
        "e8_nodelay_off_summary": e8_off[e8_off.rfind("{"):] if "{" in e8_off else e8_off,
    }
    (RAW_DIR / "docker_transport_evidence.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def phase3_e7_hping3_syn_flood() -> list[dict[str, Any]]:
    print("=== [Phase 3] E7 Real hping3 SYN Flood inside Isolated attack_net ===")
    scenarios = [
        ("syncookies_0_small_backlog", 0, 64, 600, 5.0),
        ("syncookies_1_defended", 1, 1024, 600, 1.0),
        ("syncookies_1_strict_ip_lockout", 1, 1024, 5, 8.0),
    ]
    rows = []
    for name, cookies, backlog, max_prelogin, prelogin_to in scenarios:
        dexec("server", f"rm -f /tmp/e7_{name}.db*")
        start_exam_server_in_container(
            "server_async.py",
            backlog=backlog,
            somaxconn=backlog,
            syncookies=cookies,
            max_prelogin_ip=max_prelogin,
            prelogin_timeout=prelogin_to,
            db_path=f"/tmp/e7_{name}.db",
        )
        before_nstat = parse_nstat(
            dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops").stdout
        )
        if name == "syncookies_1_defended":
            dexec("server", "nohup tcpdump -i eth0 -nn -c 2000 -w /results/pcaps/e7_syn_flood.pcap 'tcp port 9000' >/dev/null 2>&1 &")

        # Launch real hping3 SYN flood from attacker -> 172.28.50.2 (isolated attack_net)
        dexec("attacker", "nohup timeout 6s hping3 -S -p 9000 --flood 172.28.50.2 >/dev/null 2>&1 &")
        time.sleep(0.5)
        ss_during = dexec("server", "ss -s").stdout
        legit_out = dexec(
            "clients-lab",
            "python -m loadgen.runner --host 172.28.20.2 --port 9000 --clients 50 --mode full_exam --burst-window 2.0 --saves 2 --csv-out /tmp/e7_legit.csv",
            timeout=60,
        ).stdout
        dexec("attacker", "pkill -9 hping3 || true")
        if name == "syncookies_1_defended":
            dexec("server", "pkill -INT tcpdump || true; sleep 0.3")

        after_nstat = parse_nstat(
            dexec("server", "nstat -az TcpExtSyncookiesSent TcpExtSyncookiesRecv TcpExtTCPReqQFullDrop TcpExtListenDrops").stdout
        )
        deltas = {k: after_nstat.get(k, 0) - before_nstat.get(k, 0) for k in after_nstat}
        idx = legit_out.rfind("{")
        legit_json = json.loads(legit_out[idx:]) if idx != -1 else {}
        row = {
            "scenario": name,
            "tcp_syncookies": cookies,
            "backlog": backlog,
            "max_prelogin_per_ip": max_prelogin,
            "legit_submitted": legit_json.get("submitted_clients", 0),
            "legit_total": 50,
            "legit_errors": legit_json.get("error_records", 0),
            "nstat_deltas": deltas,
            "ss_during_flood": ss_during.strip(),
        }
        rows.append(row)
        print(
            f"  {name:<30} legit={row['legit_submitted']}/50 "
            f"err={row['legit_errors']} nstat={deltas}"
        )

    (RAW_DIR / "docker_e7_synflood.json").write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser(description="Run full Docker Linux evaluation (Phases 2 & 3)")
    parser.add_argument("--skip-build", action="store_true", default=True)
    args = parser.parse_args()

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    PCAP_DIR.mkdir(parents=True, exist_ok=True)

    print("Bringing up 6-container isolated Docker labnet...")
    dcomp("up", "-d", "--no-build" if args.skip_build else "--build", check=True)
    time.sleep(3)
    try:
        phase2_env_and_profiles()
        phase2_e1_scale()
        phase2_e2_burst_and_syn_pcap()
        phase2_e3_e5_scale()
        phase2_e4_e6_e8_captures()
        phase3_e7_hping3_syn_flood()
    finally:
        print("Tearing down Docker labnet...")
        dcomp("down", "--remove-orphans", check=False)


if __name__ == "__main__":
    main()
