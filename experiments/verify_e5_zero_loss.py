"""E5 Zero-Loss Crash-and-Restart Verification Script (Member A)."""

from __future__ import annotations

import argparse
import random
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from protocol import read_frame, write_frame  # noqa: E402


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


def run_e5_verification(
    server_script: str = "server_async.py",
    flush_policy: str = "group_commit",
    clients: int = 20,
    questions_per_client: int = 5,
    disconnect_rate: float = 0.05,
    seed: int = 42,
) -> None:
    rng = random.Random(seed)
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "e5_crash.db"
        port1 = _free_port()
        cmd1 = [
            sys.executable,
            str(ROOT / server_script),
            "--host",
            "127.0.0.1",
            "--port",
            str(port1),
            "--db",
            str(db_path),
            "--flush-policy",
            flush_policy,
        ]
        proc1 = subprocess.Popen(cmd1, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        acked: dict[str, tuple[str, set[str]]] = {}
        disconnect_recoveries = 0

        try:
            _wait_ready(port1)
            for c in range(clients):
                sid = f"e5-student-{c}"
                saved: set[str] = set()
                sock = socket.create_connection(("127.0.0.1", port1), timeout=5.0)
                try:
                    write_frame(
                        sock,
                        {"type": "LOGIN", "seq": 1, "student_id": sid, "exam_id": "E5-TEST"},
                    )
                    l_ack = read_frame(sock)
                    assert l_ack and l_ack["ok"], f"LOGIN failed: {l_ack}"
                    tok = l_ack["token"]
                    for q in range(1, questions_per_client + 1):
                        if rng.random() < disconnect_rate:
                            # Simulate sudden network drop + backoff with jitter + RESUME.
                            sock.close()
                            time.sleep(rng.uniform(0.01, 0.04))
                            sock = socket.create_connection(("127.0.0.1", port1), timeout=5.0)
                            write_frame(sock, {"type": "RESUME", "seq": 50 + q, "token": tok})
                            res_ack = read_frame(sock)
                            assert res_ack and res_ack["ok"]
                            assert set(res_ack["saved_questions"].keys()) == saved
                            disconnect_recoveries += 1

                        qid = f"Q{q}"
                        write_frame(
                            sock,
                            {
                                "type": "SAVE",
                                "seq": 1 + q,
                                "token": tok,
                                "question_id": qid,
                                "answer": f"ans-{sid}-{qid}",
                            },
                        )
                        s_ack = read_frame(sock)
                        assert s_ack and s_ack["ok"], f"SAVE failed: {s_ack}"
                        saved.add(qid)
                    acked[sid] = (tok, saved)
                finally:
                    sock.close()
        finally:
            crash_t0 = time.perf_counter()
            proc1.kill()
            proc1.wait(timeout=5.0)

        port2 = _free_port()
        cmd2 = [
            sys.executable,
            str(ROOT / server_script),
            "--host",
            "127.0.0.1",
            "--port",
            str(port2),
            "--db",
            str(db_path),
            "--flush-policy",
            flush_policy,
        ]
        proc2 = subprocess.Popen(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        lost = 0
        try:
            _wait_ready(port2)
            recovery_ms = (time.perf_counter() - crash_t0) * 1000.0
            for sid, (tok, expected_qids) in acked.items():
                with socket.create_connection(("127.0.0.1", port2), timeout=5.0) as sock:
                    write_frame(sock, {"type": "RESUME", "seq": 100, "token": tok})
                    r_ack = read_frame(sock)
                    assert r_ack and r_ack["ok"], f"RESUME failed for {sid}: {r_ack}"
                    recovered = set(r_ack["saved_questions"].keys())
                    missing = expected_qids - recovered
                    lost += len(missing)

                    write_frame(sock, {"type": "SUBMIT", "seq": 101, "token": tok})
                    sub_ack = read_frame(sock)
                    assert sub_ack and sub_ack["ok"]
        finally:
            proc2.terminate()
            proc2.wait(timeout=5.0)

        total_acked = clients * questions_per_client
        print(
            f"E5 Verification ({server_script}, {flush_policy}): "
            f"acked={total_acked}, disconnect_resumes={disconnect_recoveries}, "
            f"lost={lost}, recovery_ms={recovery_ms:.1f} ms"
        )
        assert lost == 0, f"Detected {lost} lost answers!"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verify zero lost answers across crash/restart")
    parser.add_argument("--server", default="server_async.py", choices=("server_async.py", "server_threaded.py", "server_pool.py"))
    parser.add_argument("--flush-policy", default="group_commit", choices=("per_save", "group_commit"))
    parser.add_argument("--clients", type=int, default=20)
    parser.add_argument("--questions", type=int, default=5)
    parser.add_argument("--disconnect-rate", type=float, default=0.05)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    run_e5_verification(
        server_script=args.server,
        flush_policy=args.flush_policy,
        clients=args.clients,
        questions_per_client=args.questions,
        disconnect_rate=args.disconnect_rate,
        seed=args.seed,
    )
