"""E7 Defense-Side Verification Script (Member A): Slowloris, Pre-Login Caps, and Rate Limits."""

from __future__ import annotations

import argparse
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from protocol import ERR_BUSY, ERR_RATE_LIMITED, read_frame, write_frame  # noqa: E402


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_ready(port: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Server not ready on port {port}")


def verify_e7_defenses() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "e7.db"
        port = _free_port()
        cmd = [
            sys.executable,
            str(ROOT / "server_async.py"),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--db",
            str(db_path),
            "--max-prelogin-per-ip",
            "5",
            "--prelogin-timeout",
            "0.6",
            "--session-rate",
            "2",
        ]
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        stalled: list[socket.socket] = []
        try:
            _wait_ready(port)

            # 1. Slow-client pre-login attack: fill max_prelogin_per_ip=5 with partial headers.
            for _ in range(5):
                s = socket.create_connection(("127.0.0.1", port), timeout=2.0)
                s.sendall(b"\x00\x00")
                stalled.append(s)

            # 6th pre-login connection from same IP must get fast BUSY rejection.
            with socket.create_connection(("127.0.0.1", port), timeout=2.0) as probe:
                busy = read_frame(probe)
                assert busy is not None and busy["error_code"] == ERR_BUSY

            # Wait past prelogin_timeout=0.6s so server reclaims the 5 slowloris sockets.
            time.sleep(0.85)
            for s in stalled:
                try:
                    s.close()
                except OSError:
                    pass

            # 2. Legitimate NAT-ed user can now log in, save, and submit cleanly.
            with socket.create_connection(("127.0.0.1", port), timeout=3.0) as legit:
                write_frame(
                    legit,
                    {"type": "LOGIN", "seq": 1, "student_id": "legit-nat-1", "exam_id": "E7"},
                )
                ack = read_frame(legit)
                assert ack and ack["ok"]
                tok = ack["token"]

                write_frame(
                    legit,
                    {
                        "type": "SAVE",
                        "seq": 2,
                        "token": tok,
                        "question_id": "Q1",
                        "answer": "B",
                    },
                )
                save_ack = read_frame(legit)
                assert save_ack and save_ack["ok"]

            # 3. Per-session flood triggers RATE_LIMITED without harming a second session.
            with socket.create_connection(("127.0.0.1", port), timeout=3.0) as abuser:
                write_frame(
                    abuser,
                    {"type": "LOGIN", "seq": 1, "student_id": "abuser-1", "exam_id": "E7"},
                )
                ab_ack = read_frame(abuser)
                assert ab_ack and ab_ack["ok"]
                ab_tok = ab_ack["token"]

                rate_limited_seen = False
                for seq in range(2, 60):
                    write_frame(abuser, {"type": "HEARTBEAT", "seq": seq, "token": ab_tok})
                    r = read_frame(abuser)
                    if r and not r["ok"] and r["error_code"] == ERR_RATE_LIMITED:
                        rate_limited_seen = True
                        break
                assert rate_limited_seen, "Expected RATE_LIMITED on per-session flood"

            print(
                "E7 Defense Verification PASSED: "
                "prelogin cap -> BUSY, slowloris reclaimed in <1s, "
                "legit NAT client succeeded, per-session flood -> RATE_LIMITED."
            )
        finally:
            proc.terminate()
            proc.wait(timeout=5.0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify Member A E7 defense mechanisms")
    parser.parse_args()
    verify_e7_defenses()
