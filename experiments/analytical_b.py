"""Member B Analytical Models: TIME_WAIT & port limit, SYN-loss delay, and dead-peer detection (Task B11)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def time_wait_model(
    conn_rate_rps: float,
    *,
    time_wait_s: float = 60.0,
    ephemeral_ports: int = 28232,
) -> dict[str, Any]:
    """Little's Law estimate for TIME_WAIT socket occupancy and ephemeral-port exhaustion limit."""
    expected_tw = max(0.0, conn_rate_rps) * max(0.0, time_wait_s)
    max_rate_rps = (ephemeral_ports / time_wait_s) if time_wait_s > 0 else float("inf")
    util = (expected_tw / ephemeral_ports) if ephemeral_ports > 0 else float("inf")
    return {
        "conn_rate_rps": round(conn_rate_rps, 3),
        "time_wait_s": time_wait_s,
        "ephemeral_ports": ephemeral_ports,
        "expected_time_wait_sockets": round(expected_tw, 2),
        "max_sustainable_rate_rps": round(max_rate_rps, 2),
        "port_utilization": round(util, 4),
        "exhausted": expected_tw >= ephemeral_ports,
        "note": "Linux TIME_WAIT is hardcoded TCP_TIMEWAIT_LEN=60s; tcp_fin_timeout only governs FIN-WAIT-2.",
    }


def syn_loss_delay_model(
    rtt_s: float,
    loss_prob: float,
    *,
    syn_retries: int = 6,
    initial_rto_s: float = 1.0,
    linear_timeouts: int = 0,
) -> dict[str, Any]:
    """Expected TCP handshake setup delay under initial SYN loss.

    When linear_timeouts=0 (classic RFC 6298), step intervals double: [1, 2, 4, 8, ...] -> [1, 3, 7, 15, ...].
    When linear_timeouts=4 (verified Linux 6.18.58.1 net.ipv4.tcp_syn_linear_timeouts=4), retries 1..4 stay ~1s
    (intervals [1, 1, 1, 1, 1, 2] -> cumulative [1, 2, 3, 4, 5, 7 s]).
    """
    p = min(max(loss_prob, 0.0), 0.999999)
    backoffs = []
    for i in range(syn_retries):
        if i <= linear_timeouts:
            backoffs.append(initial_rto_s)
        else:
            backoffs.append(initial_rto_s * (2 ** (i - linear_timeouts)))
    cum_delays = [0.0]
    acc = 0.0
    for b in backoffs:
        acc += b
        cum_delays.append(acc)

    success_probs: list[float] = []
    expected_wait = 0.0
    cond_total = 0.0
    for k in range(syn_retries + 1):
        pk = (p**k) * (1.0 - p)
        success_probs.append(pk)
        expected_wait += pk * (cum_delays[k] + rtt_s)
        cond_total += pk

    fail_prob = p ** (syn_retries + 1)
    expected_given_success = (expected_wait / cond_total) if cond_total > 0 else float("inf")

    # Compute p95 and p99 setup delay from discrete CDF
    cdf = 0.0
    p95_s = cum_delays[-1] + rtt_s
    p99_s = cum_delays[-1] + rtt_s
    found_95 = False
    for k, pk in enumerate(success_probs):
        cdf += pk
        if not found_95 and cdf >= 0.95:
            p95_s = cum_delays[k] + rtt_s
            found_95 = True
        if cdf >= 0.99:
            p99_s = cum_delays[k] + rtt_s
            break

    return {
        "rtt_ms": round(rtt_s * 1000.0, 2),
        "syn_loss_prob": p,
        "retransmit_schedule_s": cum_delays[1:],
        "expected_setup_ms": round(expected_given_success * 1000.0, 2),
        "p95_setup_ms": round(p95_s * 1000.0, 2),
        "p99_setup_ms": round(p99_s * 1000.0, 2),
        "handshake_fail_prob": round(fail_prob, 8),
    }


def dead_peer_detection_model(
    *,
    keepalive_idle_s: int = 60,
    keepalive_intvl_s: int = 10,
    keepalive_cnt: int = 5,
    heartbeat_interval_s: float = 15.0,
    read_timeout_s: float = 45.0,
    mobile_loss_prob: float = 0.02,
) -> dict[str, Any]:
    """Worst-case dead-peer detection times: tuned TCP keep-alive vs Linux default vs app heartbeat."""
    keepalive_worst_s = keepalive_idle_s + keepalive_intvl_s * keepalive_cnt
    linux_default_worst_s = 7200 + 75 * 9  # 7875s (> 2 hours)
    missed_heartbeats = int(read_timeout_s // heartbeat_interval_s) if heartbeat_interval_s > 0 else 0
    # Probability all `missed_heartbeats` consecutive round-trip heartbeats fail independently on 2% loss
    # (1 - (1 - p)^2) per RTT ~= 3.96% single-heartbeat loss -> k consecutive losses is tiny.
    single_hb_fail = 1.0 - ((1.0 - mobile_loss_prob) ** 2)
    false_disconnect_prob = single_hb_fail ** max(1, missed_heartbeats)
    return {
        "keepalive_worst_case_s": float(keepalive_worst_s),
        "linux_default_keepalive_s": float(linux_default_worst_s),
        "app_read_timeout_worst_case_s": float(read_timeout_s),
        "missed_heartbeats_tolerated": missed_heartbeats,
        "mobile_false_disconnect_prob": round(false_disconnect_prob, 8),
    }


def print_default_report() -> None:
    print("=== Member B Analytical Models (Task B11) ===")
    for rate in (33.3, 200.0, 500.0):
        tw = time_wait_model(rate)
        print(
            f"[TIME_WAIT] rate={tw['conn_rate_rps']}/s -> expected={tw['expected_time_wait_sockets']} sockets, "
            f"max_rate={tw['max_sustainable_rate_rps']}/s, util={tw['port_utilization']*100:.1f}%, exhausted={tw['exhausted']}"
        )

    for name, rtt, loss in (("lab", 0.004, 0.0), ("hostel", 0.030, 0.001), ("mobile", 0.120, 0.02), ("burst_syn_drop", 0.030, 0.10)):
        syn_rfc = syn_loss_delay_model(rtt, loss, linear_timeouts=0)
        syn_linux = syn_loss_delay_model(rtt, loss, linear_timeouts=4)
        print(
            f"[SYN-loss:{name}] RFC6298 E[setup]={syn_rfc['expected_setup_ms']} ms (p99={syn_rfc['p99_setup_ms']} ms) | "
            f"Linux6.18(lin=4) sched={syn_linux['retransmit_schedule_s']} E[setup]={syn_linux['expected_setup_ms']} ms (p99={syn_linux['p99_setup_ms']} ms)"
        )

    dp = dead_peer_detection_model()
    print(
        f"[Dead-peer] tuned keepalive worst={dp['keepalive_worst_case_s']}s "
        f"(vs Linux default {dp['linux_default_keepalive_s']}s), "
        f"app read_timeout={dp['app_read_timeout_worst_case_s']}s "
        f"(mobile false-disconnect prob={dp['mobile_false_disconnect_prob']})"
    )


def compare_with_dir(raw_dir: Path) -> None:
    print(f"\n=== Analytical vs Measured Comparison ({raw_dir}) ===")
    e2_path = raw_dir / "e2_summary.json"
    if e2_path.exists():
        e2 = json.loads(e2_path.read_text(encoding="utf-8"))
        print("[E2 Start Burst]")
        for row in e2.get("configs", []):
            pred = syn_loss_delay_model(0.002, float(row.get("error_rate_mean", 0.0)))
            print(
                f"  window={row['window_s']}s backlog={row['backlog']} -> "
                f"measured setup_mean={row['setup_mean_ms_mean']} ms (p95={row['setup_p95_ms_mean']} ms), "
                f"analytical E[setup]={pred['expected_setup_ms']} ms"
            )
    e4_path = raw_dir / "e4_summary.json"
    if e4_path.exists():
        e4 = json.loads(e4_path.read_text(encoding="utf-8"))
        print("[E4 TIME_WAIT]")
        for row in e4.get("configs", []):
            rate = float(row.get("handshakes_per_s_mean", 0.0))
            pred = time_wait_model(rate)
            print(
                f"  {row['label']} -> rate={rate:.2f}/s, "
                f"predicted_TW={pred['expected_time_wait_sockets']}, "
                f"measured_peak_TW={row['peak_time_wait_mean']}"
            )
    e6_path = raw_dir / "e6_summary.json"
    if e6_path.exists():
        e6 = json.loads(e6_path.read_text(encoding="utf-8"))
        dp = dead_peer_detection_model()
        print("[E6 Dead-Peer Detection]")
        print(
            f"  analytical heartbeat read_timeout={dp['app_read_timeout_worst_case_s']}s, "
            f"tuned keepalive={dp['keepalive_worst_case_s']}s | "
            f"measured detection={e6.get('detection_times_s', {})}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Member B analytical models & measurement comparison")
    parser.add_argument("--compare-dir", default="", help="Directory containing e2/e4/e6 summary JSONs")
    args = parser.parse_args()
    print_default_report()
    if args.compare_dir:
        compare_with_dir(Path(args.compare_dir))


if __name__ == "__main__":
    main()
