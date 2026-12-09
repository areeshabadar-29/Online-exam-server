"""Member A Analytical Models: SYN/accept queue sizing, Little's Law, and M/M/1 & M/M/c."""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class QueueAnalysis:
    arrival_rate_rps: float
    service_rate_rps: float
    servers: int
    utilization_rho: float
    stable: bool
    mean_queue_len_lq: float
    mean_system_len_l: float
    mean_wait_queue_wq_s: float
    mean_response_time_w_s: float


def littles_law_concurrency(arrival_rate_rps: float, mean_response_s: float) -> float:
    """Compute mean in-system concurrency L = lambda * W."""
    return arrival_rate_rps * mean_response_s


def recommended_accept_backlog(
    logins: int,
    burst_window_s: float,
    accept_service_ms: float = 2.0,
    safety_factor: float = 2.0,
) -> dict[str, float]:
    """Estimate SYN/accept queue sizing for N logins arriving in T seconds."""
    lam = logins / burst_window_s
    mu = 1000.0 / accept_service_ms
    expected_in_flight = lam / mu if mu > 0 else float("inf")
    recommended = max(128, math.ceil(expected_in_flight * safety_factor))
    return {
        "arrival_rate_rps": round(lam, 2),
        "accept_capacity_rps": round(mu, 2),
        "expected_backlog_depth": round(expected_in_flight, 2),
        "recommended_somaxconn": recommended,
    }


def analyze_mmc(
    arrival_rate_rps: float,
    service_rate_per_server_rps: float,
    servers: int = 1,
) -> QueueAnalysis:
    """Compute exact steady-state M/M/1 or M/M/c queueing metrics (Erlang-C)."""
    if servers < 1:
        raise ValueError("servers must be >= 1")
    lam = arrival_rate_rps
    mu = service_rate_per_server_rps
    rho = lam / (servers * mu)
    if rho >= 1.0:
        return QueueAnalysis(
            arrival_rate_rps=lam,
            service_rate_rps=mu,
            servers=servers,
            utilization_rho=rho,
            stable=False,
            mean_queue_len_lq=float("inf"),
            mean_system_len_l=float("inf"),
            mean_wait_queue_wq_s=float("inf"),
            mean_response_time_w_s=float("inf"),
        )

    if servers == 1:
        lq = (rho ** 2) / (1.0 - rho)
        l = rho / (1.0 - rho)
        wq = lq / lam if lam > 0 else 0.0
        w = 1.0 / (mu - lam)
        return QueueAnalysis(
            arrival_rate_rps=lam,
            service_rate_rps=mu,
            servers=1,
            utilization_rho=rho,
            stable=True,
            mean_queue_len_lq=lq,
            mean_system_len_l=l,
            mean_wait_queue_wq_s=wq,
            mean_response_time_w_s=w,
        )

    a = lam / mu  # Offered load in Erlangs
    sum_terms = sum((a ** n) / math.factorial(n) for n in range(servers))
    last_term = ((a ** servers) / math.factorial(servers)) * (1.0 / (1.0 - rho))
    p0 = 1.0 / (sum_terms + last_term)
    p_wait = last_term * p0
    lq = p_wait * rho / (1.0 - rho)
    l = lq + a
    wq = lq / lam if lam > 0 else 0.0
    w = wq + (1.0 / mu)
    return QueueAnalysis(
        arrival_rate_rps=lam,
        service_rate_rps=mu,
        servers=servers,
        utilization_rho=rho,
        stable=True,
        mean_queue_len_lq=lq,
        mean_system_len_l=l,
        mean_wait_queue_wq_s=wq,
        mean_response_time_w_s=w,
    )


def print_default_report() -> None:
    print("=== Member A Analytical Queueing Summary ===")
    for window in (60.0, 10.0):
        b = recommended_accept_backlog(2000, window)
        print(f"Start burst (2000 logins / {window:.0f}s): {b}")

    # Steady state: 2000 students saving every 30s -> ~66.7 req/s (+ heartbeats every 15s -> 133.3 req/s)
    steady = analyze_mmc(arrival_rate_rps=200.0, service_rate_per_server_rps=250.0, servers=1)
    print(f"Steady state M/M/1 (lambda=200/s, mu=250/s): rho={steady.utilization_rho:.2f}, W={steady.mean_response_time_w_s*1000:.2f} ms, L={steady.mean_system_len_l:.2f}")

    # Deadline spike: 2000 submits in 5s -> 400 req/s; compare per-save fsync vs group commit
    spike_per_save = analyze_mmc(arrival_rate_rps=400.0, service_rate_per_server_rps=150.0, servers=1)
    spike_group = analyze_mmc(arrival_rate_rps=400.0, service_rate_per_server_rps=1000.0, servers=1)
    print(f"Deadline spike M/M/1 (per-save mu=150/s): stable={spike_per_save.stable}, rho={spike_per_save.utilization_rho:.2f}")
    print(f"Deadline spike M/M/1 (group-commit mu=1000/s): stable={spike_group.stable}, rho={spike_group.utilization_rho:.2f}, W={spike_group.mean_response_time_w_s*1000:.2f} ms")


def compare_with_measurements(json_path: Path) -> None:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    print(f"\n=== Analytical Model vs Measured Comparison ({json_path}) ===")
    for row in data.get("e1", []):
        rps = float(row["throughput_rps_mean"])
        w_s = float(row["mean_ms_mean"]) / 1000.0
        l_est = littles_law_concurrency(rps, w_s)
        print(
            f"  [E1] {row['server']:<19} clients={row['clients']:<4} "
            f"lambda_meas={rps:<7} W_meas={row['mean_ms_mean']:<6}ms "
            f"Little's L=lambda*W={l_est:.2f} (active in-flight)"
        )
    for row in data.get("e3", []):
        rps = float(row["throughput_rps_mean"])
        w_s = float(row["mean_ms_mean"]) / 1000.0
        l_est = littles_law_concurrency(rps, w_s)
        print(
            f"  [E3] policy={row['flush_policy']:<12} nodelay={str(row['tcp_nodelay']):<5} "
            f"lambda_meas={rps:<7} W_meas={row['mean_ms_mean']:<6}ms "
            f"Little's L={l_est:.2f}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Run Member A analytical queue models")
    parser.add_argument(
        "--compare-json",
        default=None,
        help="Optional E1/E3 JSON summary to compare against analytical predictions",
    )
    args = parser.parse_args()
    print_default_report()
    if args.compare_json:
        p = Path(args.compare_json)
        if p.exists():
            compare_with_measurements(p)
        else:
            print(f"Comparison file not found: {p}")
