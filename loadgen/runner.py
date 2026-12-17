"""CLI multi-client launcher for realistic load generation (Tasks B4 & B5)."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import random
import sys
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loadgen.behaviors import assign_groups, deadline_spike_offsets, poisson_arrivals, uniform_arrivals
from loadgen.client import ClientConfig, ClientResult, ExamClient
from metrics import MetricsCollector


def raise_nofile_limit(target: int = 65535) -> tuple[int, int] | None:
    """Raise RLIMIT_NOFILE on POSIX systems when permitted."""
    try:
        import resource  # type: ignore

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        new_soft = min(target, hard) if hard != resource.RLIM_INFINITY else target
        if new_soft > soft:
            resource.setrlimit(resource.RLIMIT_NOFILE, (new_soft, hard))
        return resource.getrlimit(resource.RLIMIT_NOFILE)
    except Exception:
        return None


async def run_load_scenario(
    *,
    host: str,
    port: int,
    clients: int,
    mode: str = "full_exam",
    arrival_mode: str = "uniform",
    burst_window_s: float = 0.0,
    group_mode: str = "mixed",
    seed: int = 42,
    source_ips: list[str] | None = None,
    persistent: bool = True,
    close_mode: str = "client",
    tcp_nodelay: bool = True,
    recv_buf_bytes: int | None = None,
    send_buf_bytes: int | None = None,
    autosave_interval_s: float = 0.05,
    heartbeat_interval_s: float = 0.05,
    think_time_mean_s: float = 0.0,
    num_saves: int = 3,
    disconnect_prob: float = 0.05,
    slow_ratio: float = 0.02,
    simulate_lost_ack_prob: float = 0.0,
    max_concurrency: int = 512,
    emulate_group_rtt: bool = False,
    csv_out: Path | None = None,
) -> dict[str, Any]:
    """Run N concurrent student clients and optionally write per-request CSV matching metrics.py."""
    raise_nofile_limit()
    rng = random.Random(seed)
    groups = assign_groups(clients, group_mode, rng)
    ips = [ip for ip in (source_ips or []) if ip]

    if mode == "deadline_spike":
        offsets = deadline_spike_offsets(clients, burst_window_s or 5.0, rng)
    elif arrival_mode == "poisson":
        offsets = poisson_arrivals(clients, burst_window_s, rng)
    else:
        offsets = uniform_arrivals(clients, burst_window_s, rng)

    rtt_by_group = {"lab": 4.0, "hostel": 30.0, "mobile": 120.0}
    sem = asyncio.Semaphore(max(1, max_concurrency))
    slow_count = round(clients * max(0.0, slow_ratio)) if mode == "full_exam" else 0
    slow_indices = set(rng.sample(range(clients), min(clients, slow_count))) if slow_count > 0 else set()
    spike_ready_count = 0
    spike_go = asyncio.Event()
    spike_t0: float | None = None

    async def _run_one(idx: int) -> ClientResult:
        grp = groups[idx]
        src_ip = ips[idx % len(ips)] if ips else None
        emulated_rtt = rtt_by_group.get(grp, 0.0) if emulate_group_rtt else 0.0
        cfg = ClientConfig(
            host=host,
            port=port,
            group=grp,
            seed=seed + idx * 997,
            source_ip=src_ip,
            tcp_nodelay=tcp_nodelay,
            recv_buf_bytes=recv_buf_bytes,
            send_buf_bytes=send_buf_bytes,
            persistent=persistent,
            close_mode=close_mode,
            autosave_interval_s=autosave_interval_s,
            heartbeat_interval_s=heartbeat_interval_s,
            think_time_mean_s=think_time_mean_s,
            num_saves=num_saves,
            disconnect_prob=disconnect_prob,
            slow_client=(idx in slow_indices),
            simulate_lost_ack_prob=simulate_lost_ack_prob,
            emulated_rtt_ms=emulated_rtt,
        )
        client = ExamClient(f"stu-{seed}-{idx:04d}", cfg)
        if mode == "deadline_spike":
            nonlocal spike_ready_count, spike_t0
            login_ok = False
            async with sem:
                try:
                    lresp = await client.login()
                    login_ok = bool(lresp.get("ok"))
                except Exception:
                    login_ok = False
            spike_ready_count += 1
            if spike_ready_count >= clients:
                spike_t0 = time.perf_counter()
                spike_go.set()
            await spike_go.wait()
            if not login_ok or client.token is None:
                await client.close()
                return ClientResult(
                    student_id=client.student_id,
                    group=grp,
                    completed=False,
                    submitted=False,
                    handshakes=client.handshakes,
                    reconnects=client.reconnects,
                    bytes_sent=client.bytes_sent,
                    bytes_recv=client.bytes_recv,
                    records=list(client.records),
                    failure_reason="LOGIN_FAILED",
                )
            await asyncio.sleep(offsets[idx])
            try:
                sub = await client.submit()
                ok = bool(sub.get("ok"))
                return ClientResult(
                    student_id=client.student_id,
                    group=grp,
                    completed=ok,
                    submitted=ok,
                    handshakes=client.handshakes,
                    reconnects=client.reconnects,
                    bytes_sent=client.bytes_sent,
                    bytes_recv=client.bytes_recv,
                    records=list(client.records),
                    failure_reason="" if ok else str(sub.get("error_code", "SUBMIT_FAILED")),
                )
            except Exception as exc:
                await client.close()
                return ClientResult(
                    student_id=client.student_id,
                    group=grp,
                    completed=False,
                    submitted=False,
                    handshakes=client.handshakes,
                    reconnects=client.reconnects,
                    bytes_sent=client.bytes_sent,
                    bytes_recv=client.bytes_recv,
                    records=list(client.records),
                    failure_reason=str(exc),
                )

        async with sem:
            if mode == "login_burst":
                return await client.run_login_only(start_delay_s=offsets[idx])
            if mode in ("persistent", "per_request", "request_burst"):
                return await client.run_request_burst(num_saves, start_delay_s=offsets[idx])
            return await client.run_full_exam(start_delay_s=offsets[idx])

    t_start = time.perf_counter()
    results = await asyncio.gather(*(_run_one(i) for i in range(clients)))
    t_end = time.perf_counter()
    elapsed_s = t_end - t_start
    spike_elapsed_s = (t_end - spike_t0) if spike_t0 is not None else elapsed_s

    all_records = [rec for res in results for rec in res.records]
    all_records.sort(key=lambda r: r.timestamp)

    if csv_out is not None:
        csv_out.parent.mkdir(parents=True, exist_ok=True)
        with csv_out.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(MetricsCollector.CSV_COLUMNS)
            for rec in all_records:
                writer.writerow(rec.to_csv_row())

    completed = sum(1 for r in results if r.completed)
    submitted = sum(1 for r in results if r.submitted)
    total_handshakes = sum(r.handshakes for r in results)
    total_reconnects = sum(r.reconnects for r in results)
    total_reqs = len(all_records)
    ok_reqs = sum(1 for r in all_records if r.result == "ok")
    err_reqs = total_reqs - ok_reqs

    return {
        "clients": clients,
        "mode": mode,
        "arrival_mode": arrival_mode,
        "burst_window_s": burst_window_s,
        "group_mode": group_mode,
        "seed": seed,
        "elapsed_s": round(elapsed_s, 4),
        "spike_elapsed_s": round(spike_elapsed_s, 4),
        "completed_clients": completed,
        "submitted_clients": submitted,
        "failed_clients": clients - completed,
        "total_records": total_reqs,
        "ok_records": ok_reqs,
        "error_records": err_reqs,
        "total_handshakes": total_handshakes,
        "total_reconnects": total_reconnects,
        "csv_path": str(csv_out) if csv_out else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Member B realistic exam load generator")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9000)
    parser.add_argument("--clients", type=int, default=100)
    parser.add_argument(
        "--mode",
        choices=("full_exam", "login_burst", "deadline_spike", "persistent", "per_request"),
        default="full_exam",
    )
    parser.add_argument("--arrival-mode", choices=("uniform", "poisson"), default="uniform")
    parser.add_argument("--burst-window", type=float, default=5.0)
    parser.add_argument("--group", default="mixed", help="'mixed' (50/30/20) or lab|hostel|mobile")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--source-ips", default="", help="Comma-separated local source IPs")
    parser.add_argument("--close-mode", choices=("client", "server"), default="client")
    parser.add_argument("--no-nodelay", action="store_true")
    parser.add_argument("--recv-buf", type=int, default=None)
    parser.add_argument("--send-buf", type=int, default=None)
    parser.add_argument("--autosave-interval", type=float, default=0.05)
    parser.add_argument("--heartbeat-interval", type=float, default=0.05)
    parser.add_argument("--think-time", type=float, default=0.0)
    parser.add_argument("--saves", type=int, default=3)
    parser.add_argument("--disconnect-prob", type=float, default=0.05)
    parser.add_argument("--slow-ratio", type=float, default=0.02)
    parser.add_argument("--lost-ack-prob", type=float, default=0.0)
    parser.add_argument("--max-concurrency", type=int, default=512)
    parser.add_argument("--emulate-group-rtt", action="store_true")
    parser.add_argument("--csv-out", default="data/raw/loadgen_client.csv")
    args = parser.parse_args()

    persistent = args.mode != "per_request"
    ips = [x.strip() for x in args.source_ips.split(",") if x.strip()]
    summary = asyncio.run(
        run_load_scenario(
            host=args.host,
            port=args.port,
            clients=args.clients,
            mode=args.mode,
            arrival_mode=args.arrival_mode,
            burst_window_s=args.burst_window,
            group_mode=args.group,
            seed=args.seed,
            source_ips=ips,
            persistent=persistent,
            close_mode=args.close_mode,
            tcp_nodelay=not args.no_nodelay,
            recv_buf_bytes=args.recv_buf,
            send_buf_bytes=args.send_buf,
            autosave_interval_s=args.autosave_interval,
            heartbeat_interval_s=args.heartbeat_interval,
            think_time_mean_s=args.think_time,
            num_saves=args.saves,
            disconnect_prob=args.disconnect_prob,
            slow_ratio=args.slow_ratio,
            simulate_lost_ack_prob=args.lost_ack_prob,
            max_concurrency=args.max_concurrency,
            emulate_group_rtt=args.emulate_group_rtt,
            csv_out=Path(args.csv_out) if args.csv_out else None,
        )
    )
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
