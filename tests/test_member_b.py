"""Tests for Member B modules: loadgen, processing, analytical models, capture parsers, and labnet."""

from __future__ import annotations

import asyncio
import csv
import math
import random
import tempfile
from pathlib import Path

import pytest

from experiments.analytical_b import (
    dead_peer_detection_model,
    syn_loss_delay_model,
    time_wait_model,
)
from experiments.capture import parse_nstat_counters, parse_ss_summary, parse_windows_netstat
from experiments.exp_e7_security import assert_isolated_lab_target
from experiments.process_results import (
    aggregate_repeats,
    jains_fairness_index,
    mean_ci95,
    percentile,
    summarize_csv,
)
from limits import ServerLimitsConfig
from loadgen.behaviors import (
    assign_groups,
    compute_backoff_s,
    generate_answer,
    poisson_arrivals,
    uniform_arrivals,
)
from loadgen.client import ClientConfig, ExamClient
from loadgen.runner import run_load_scenario
from metrics import MetricsCollector
from server_async import AsyncExamServer
from server_common import ExamServerCore

ROOT = Path(__file__).resolve().parent.parent


def test_behaviors_seeded_determinism_and_bounds() -> None:
    r1 = random.Random(77)
    r2 = random.Random(77)
    assert uniform_arrivals(20, 10.0, r1) == uniform_arrivals(20, 10.0, r2)

    r3 = random.Random(88)
    r4 = random.Random(88)
    p1 = poisson_arrivals(30, 10.0, r3)
    p2 = poisson_arrivals(30, 10.0, r4)
    assert p1 == p2
    assert p1 == sorted(p1)
    assert 0.0 <= p1[0] and p1[-1] <= 10.0001

    groups = assign_groups(100, "mixed", random.Random(42))
    assert groups.count("lab") == 50
    assert groups.count("hostel") == 30
    assert groups.count("mobile") == 20

    ans_rng = random.Random(123)
    for _ in range(25):
        ans = generate_answer(ans_rng, 200, 2048)
        assert 200 <= len(ans.encode("utf-8")) <= 2048

    b = compute_backoff_s(2, base_ms=100, retry_after_ms=300, max_ms=5000, rng=random.Random(1))
    assert 0.05 <= b <= 5.0


def test_process_results_ci_and_jains() -> None:
    vals = [10.0, 12.0, 14.0, 16.0, 18.0]
    m, half, lo, hi = mean_ci95(vals)
    assert m == pytest.approx(14.0)
    # sd = sqrt(10), se = sqrt(2), t_{0.975, 4} = 2.776445 -> half ~= 3.9265
    assert half == pytest.approx(2.776445 * math.sqrt(2.0), rel=1e-3)
    assert lo == pytest.approx(m - half)
    assert hi == pytest.approx(m + half)

    assert percentile([1.0, 2.0, 3.0, 4.0, 5.0], 50) == pytest.approx(3.0)
    assert jains_fairness_index([10.0, 10.0, 10.0]) == pytest.approx(1.0)
    assert jains_fairness_index([10.0, 0.0]) == pytest.approx(0.5)

    agg = aggregate_repeats([{"x": 10.0}, {"x": 12.0}, {"x": 14.0}, {"x": 16.0}, {"x": 18.0}])
    assert agg["repeats"] == 5
    assert agg["x_mean"] == pytest.approx(14.0)


def test_analytical_b_models() -> None:
    tw = time_wait_model(500.0, time_wait_s=60.0, ephemeral_ports=28232)
    assert tw["expected_time_wait_sockets"] == pytest.approx(30000.0)
    assert tw["exhausted"] is True

    syn_clean = syn_loss_delay_model(0.010, 0.0)
    syn_lossy = syn_loss_delay_model(0.010, 0.10)
    syn_linux = syn_loss_delay_model(0.010, 0.10, linear_timeouts=4)
    assert syn_clean["expected_setup_ms"] == pytest.approx(10.0)
    assert syn_lossy["expected_setup_ms"] > syn_clean["expected_setup_ms"]
    assert syn_lossy["retransmit_schedule_s"][:3] == [1.0, 3.0, 7.0]
    assert syn_linux["retransmit_schedule_s"] == [1.0, 2.0, 3.0, 4.0, 5.0, 7.0]

    dp = dead_peer_detection_model(
        keepalive_idle_s=60,
        keepalive_intvl_s=10,
        keepalive_cnt=5,
        heartbeat_interval_s=15.0,
        read_timeout_s=45.0,
        mobile_loss_prob=0.02,
    )
    assert dp["keepalive_worst_case_s"] == pytest.approx(110.0)
    assert dp["app_read_timeout_worst_case_s"] == pytest.approx(45.0)
    assert dp["linux_default_keepalive_s"] == pytest.approx(7875.0)
    assert dp["mobile_false_disconnect_prob"] < 1e-3


def test_capture_parsers_and_safety_guard() -> None:
    ss_txt = "Total: 150\nTCP:   42 (estab 18, closed 12, orphaned 0, timewait 11)\n"
    assert parse_ss_summary(ss_txt) == {"ESTABLISHED": 18, "TIME_WAIT": 11}

    nstat_txt = "TcpExtListenOverflows 7\nTcpExtListenDrops 9\nTcpRetransSegs 3\n"
    parsed_n = parse_nstat_counters(nstat_txt)
    assert parsed_n["TcpExtListenOverflows"] == 7
    assert parsed_n["TcpExtListenDrops"] == 9

    win_txt = (
        "  TCP    127.0.0.1:9000         0.0.0.0:0              LISTENING       1234\n"
        "  TCP    127.0.0.1:50001        127.0.0.1:9000         TIME_WAIT       0\n"
        "  TCP    127.0.0.1:50002        127.0.0.1:9000         ESTABLISHED     5678\n"
    )
    win_counts = parse_windows_netstat(win_txt, port=9000)
    assert win_counts == {"LISTENING": 1, "TIME_WAIT": 1, "ESTABLISHED": 1}

    assert_isolated_lab_target("127.0.0.1")
    assert_isolated_lab_target("172.28.10.10")
    with pytest.raises(ValueError):
        assert_isolated_lab_target("8.8.8.8")


def test_loadgen_end_to_end_idempotency_resume_and_slow_client() -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
            tmp = Path(tmpdir)
            core = ExamServerCore(
                db_path=tmp / "test.db",
                flush_policy="group_commit",
                limits_config=ServerLimitsConfig(
                    prelogin_timeout_s=0.4,
                    read_timeout_s=10.0,
                    max_prelogin_per_ip=200,
                    login_rate_per_ip=500.0,
                ),
            )
            srv = AsyncExamServer(core, host="127.0.0.1", port=0)
            port = await srv.start()
            try:
                # 1. Single client with simulated lost ACK + manual disconnect/RESUME
                cfg = ClientConfig(
                    host="127.0.0.1",
                    port=port,
                    group="lab",
                    seed=99,
                    autosave_interval_s=0.0,
                    heartbeat_interval_s=0.0,
                    num_saves=3,
                    disconnect_prob=0.0,
                    simulate_lost_ack_prob=1.0,
                )
                c = ExamClient("stu-e2e-1", cfg)
                assert (await c.login())["ok"] is True
                s1 = await c.save_answer("Q1", "answer-alpha")
                assert s1["ok"] is True
                assert s1["duplicate"] is True  # retry after simulated lost ACK hit idempotency!

                await c.close()
                res = await c.resume()
                assert res["ok"] is True
                assert "Q1" in res["saved_questions"]
                sub = await c.submit()
                assert sub["ok"] is True

                # 2. Multi-client runner produces metrics-compatible CSV
                csv_path = tmp / "loadgen.csv"
                summary = await run_load_scenario(
                    host="127.0.0.1",
                    port=port,
                    clients=10,
                    mode="full_exam",
                    burst_window_s=0.2,
                    group_mode="mixed",
                    seed=42,
                    autosave_interval_s=0.01,
                    heartbeat_interval_s=0.01,
                    num_saves=2,
                    disconnect_prob=0.2,
                    slow_ratio=0.0,
                    csv_out=csv_path,
                )
                assert summary["completed_clients"] == 10
                with csv_path.open("r", encoding="utf-8") as fh:
                    header = next(csv.reader(fh))
                assert header == MetricsCollector.CSV_COLUMNS
                csv_stats = summarize_csv(csv_path)
                assert csv_stats["ok_requests"] >= 40
                assert csv_stats["jains_clients"] > 0.8

                # 3. Slow pre-login client is disconnected by server prelogin_timeout_s=0.4
                slow_cfg = ClientConfig(
                    host="127.0.0.1",
                    port=port,
                    group="mobile",
                    seed=7,
                    slow_client=True,
                    slow_bps=2.0,
                    max_retries=0,
                    request_timeout_s=2.0,
                )
                slow = ExamClient("slow-stu", slow_cfg)
                with pytest.raises(Exception):
                    await slow.login()
            finally:
                await srv.stop()
                core.close()

    asyncio.run(_run())


def test_labnet_compose_and_lf_line_endings() -> None:
    compose = (ROOT / "labnet" / "docker-compose.yml").read_text(encoding="utf-8")
    for svc in ("server:", "router:", "clients-lab:", "clients-hostel:", "clients-mobile:", "attacker:"):
        assert svc in compose
    assert compose.count("internal: true") == 5
    assert "NET_ADMIN" in compose
    assert "cpuset:" in compose

    for folder in (ROOT / "labnet", ROOT / "experiments"):
        for sh in folder.glob("*.sh"):
            raw = sh.read_bytes()
            assert b"\r" not in raw, f"CRLF found in {sh}"
    assert b"\r" not in (ROOT / "run_all.sh").read_bytes()
