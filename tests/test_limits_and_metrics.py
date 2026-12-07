"""Tests for NAT-aware connection caps, session superseding, timeouts, and metrics."""

from __future__ import annotations

import csv
import socket
import time
from pathlib import Path

from limits import ConnectionLimiter, ServerLimitsConfig
from metrics import MetricsCollector
from protocol import ERR_BUSY, read_frame, write_frame
from server_common import ExamServerCore
from server_threaded import ThreadedExamServer


def test_limiter_global_and_prelogin_nat_caps() -> None:
    cfg = ServerLimitsConfig(max_connections=4, max_prelogin_per_ip=2)
    limiter = ConnectionLimiter(cfg)

    # Two pre-login connections from same NAT IP succeed.
    assert limiter.try_accept(1, "10.0.0.5")[0] is True
    assert limiter.try_accept(2, "10.0.0.5")[0] is True
    # Third pre-login from same IP hits pre-login cap.
    ok, _, retry_ms = limiter.try_accept(3, "10.0.0.5")
    assert ok is False
    assert retry_ms is not None and retry_ms > 0

    # Once connection 1 authenticates, its pre-login slot is freed for another NAT peer.
    limiter.bind_session(1, "tok-1")
    assert limiter.try_accept(4, "10.0.0.5")[0] is True
    assert limiter.try_accept(5, "10.0.0.6")[0] is True

    # Global cap of 4 is now full.
    assert limiter.try_accept(6, "10.0.0.7")[0] is False

    limiter.release_connection(1)
    assert limiter.try_accept(6, "10.0.0.7")[0] is True


def test_server_busy_rejection_and_session_supersede(tmp_path: Path) -> None:
    cfg = ServerLimitsConfig(
        max_connections=2,
        max_prelogin_per_ip=2,
        prelogin_timeout_s=2.0,
        read_timeout_s=5.0,
    )
    core = ExamServerCore(
        db_path=tmp_path / "limits.db",
        limits_config=cfg,
        metrics_csv=tmp_path / "metrics.csv",
    )
    srv = ThreadedExamServer(core, host="127.0.0.1", port=0)
    port = srv.start()
    try:
        c1 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        write_frame(c1, {"type": "LOGIN", "seq": 1, "student_id": "s1", "exam_id": "E1"})
        ack1 = read_frame(c1)
        assert ack1 is not None and ack1["ok"] is True
        token = ack1["token"]

        c2 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        write_frame(c2, {"type": "LOGIN", "seq": 1, "student_id": "s2", "exam_id": "E1"})
        ack2 = read_frame(c2)
        assert ack2 is not None and ack2["ok"] is True

        # 3rd connection exceeds max_connections=2 -> receives BUSY.
        c3 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        busy = read_frame(c3)
        assert busy is not None
        assert busy["ok"] is False
        assert busy["error_code"] == ERR_BUSY
        assert busy["retry_after_ms"] > 0
        c3.close()

        # Close c2 so we can test RESUME superseding c1.
        c2.close()
        time.sleep(0.05)

        c4 = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        write_frame(c4, {"type": "RESUME", "seq": 2, "token": token})
        res = read_frame(c4)
        assert res is not None and res["ok"] is True

        # Old c1 socket should be closed by the server.
        c1.settimeout(1.0)
        try:
            extra = read_frame(c1)
            assert extra is None
        except OSError:
            pass
        c1.close()
        c4.close()
    finally:
        srv.stop(close_core=True)

    # Verify CSV log written with expected headers and rows.
    with (tmp_path / "metrics.csv").open("r", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) >= 3
    assert set(MetricsCollector.CSV_COLUMNS).issubset(rows[0].keys())


def test_prelogin_slow_client_timeout(tmp_path: Path) -> None:
    cfg = ServerLimitsConfig(prelogin_timeout_s=0.3, read_timeout_s=1.0)
    core = ExamServerCore(db_path=tmp_path / "slow.db", limits_config=cfg)
    srv = ThreadedExamServer(core, host="127.0.0.1", port=0)
    port = srv.start()
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=2.0)
        # Send partial header only (Slowloris-style) and wait.
        sock.sendall(b"\x00\x00")
        sock.settimeout(2.0)
        assert read_frame(sock) is None
        sock.close()
    finally:
        srv.stop(close_core=True)
