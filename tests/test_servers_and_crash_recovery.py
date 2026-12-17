"""End-to-end tests across V1, V2, V3 servers plus kill-and-restart crash recovery."""

from __future__ import annotations

import asyncio
import concurrent.futures
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from protocol import ERR_BUSY, read_frame, write_frame
from server_async import AsyncExamServer
from server_common import ExamServerCore
from server_pool import BoundedPoolExamServer
from server_threaded import ThreadedExamServer


def _run_client_lifecycle(port: int, student_id: str) -> dict:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        write_frame(
            sock,
            {
                "type": "LOGIN",
                "seq": 1,
                "student_id": student_id,
                "exam_id": "CSC340-MIDTERM",
                "client_group": "lab",
            },
        )
        login_ack = read_frame(sock)
        assert login_ack is not None and login_ack["ok"] is True
        token = login_ack["token"]

        write_frame(sock, {"type": "GET_PAPER", "seq": 2, "token": token})
        paper = read_frame(sock)
        assert paper is not None and paper["ok"] is True
        assert len(paper["questions"]) == 10

        for idx in range(1, 4):
            write_frame(
                sock,
                {
                    "type": "SAVE",
                    "seq": 2 + idx,
                    "token": token,
                    "question_id": f"Q{idx}",
                    "answer": f"ans-{student_id}-{idx}",
                },
            )
            ack = read_frame(sock)
            assert ack is not None and ack["ok"] is True and ack["duplicate"] is False

        # Duplicate SAVE retry
        write_frame(
            sock,
            {
                "type": "SAVE",
                "seq": 5,
                "token": token,
                "question_id": "Q3",
                "answer": f"ans-{student_id}-3",
            },
        )
        dup_ack = read_frame(sock)
        assert dup_ack is not None and dup_ack["ok"] is True and dup_ack["duplicate"] is True

        write_frame(sock, {"type": "HEARTBEAT", "seq": 6, "token": token})
        hb = read_frame(sock)
        assert hb is not None and hb["ok"] is True

        write_frame(sock, {"type": "SUBMIT", "seq": 7, "token": token})
        sub = read_frame(sock)
        assert sub is not None and sub["ok"] is True and sub["status"] == "SUBMITTED"
        assert sub["saved_count"] == 3
        return sub


@pytest.mark.parametrize("model", ["v1", "v2", "v3"])
def test_concurrent_exam_lifecycle_all_models(tmp_path: Path, model: str) -> None:
    db_path = tmp_path / f"{model}.db"
    core = ExamServerCore(db_path=db_path, flush_policy="group_commit", group_commit_ms=3.0)

    if model == "v1":
        srv = ThreadedExamServer(core, host="127.0.0.1", port=0)
        port = srv.start()
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
                futs = [pool.submit(_run_client_lifecycle, port, f"s-{i}") for i in range(12)]
                for f in futs:
                    f.result(timeout=10.0)
        finally:
            srv.stop(close_core=True)

    elif model == "v2":
        srv = BoundedPoolExamServer(
            core, host="127.0.0.1", port=0, pool_size=8, queue_capacity=32
        )
        port = srv.start()
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
                futs = [pool.submit(_run_client_lifecycle, port, f"s-{i}") for i in range(12)]
                for f in futs:
                    f.result(timeout=10.0)
        finally:
            srv.stop(close_core=True)

    else:
        async def _run_v3() -> None:
            srv = AsyncExamServer(core, host="127.0.0.1", port=0)
            port = await srv.start()
            try:
                loop = asyncio.get_running_loop()
                tasks = [
                    loop.run_in_executor(None, _run_client_lifecycle, port, f"s-{i}")
                    for i in range(12)
                ]
                await asyncio.gather(*tasks)
            finally:
                await srv.stop(close_core=True)

        asyncio.run(_run_v3())


def test_v2_pool_queue_saturation_returns_busy(tmp_path: Path) -> None:
    core = ExamServerCore(db_path=tmp_path / "v2busy.db")
    srv = BoundedPoolExamServer(
        core, host="127.0.0.1", port=0, pool_size=1, queue_capacity=1
    )
    port = srv.start()
    conns: list[socket.socket] = []
    try:
        # Step 1: c0 enters worker 0; wait for its LOGIN ACK so we know worker 0
        # has deterministically dequeued c0 and is now holding the sole worker slot.
        c0 = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        write_frame(c0, {"type": "LOGIN", "seq": 1, "student_id": "hold-0", "exam_id": "E1"})
        ack0 = read_frame(c0)
        assert ack0 is not None and ack0["ok"] is True
        conns.append(c0)

        # Step 2: c1 fills the single pending queue slot (queue_capacity=1).
        c1 = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        write_frame(c1, {"type": "LOGIN", "seq": 1, "student_id": "hold-1", "exam_id": "E1"})
        conns.append(c1)
        time.sleep(0.05)

        # Step 3: 3rd connection overflows pool_size=1 + queue_capacity=1 -> immediate BUSY.
        c3 = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        conns.append(c3)
        resp = read_frame(c3)
        assert resp is not None
        assert resp["ok"] is False
        assert resp["error_code"] == ERR_BUSY
    finally:
        for c in conns:
            try:
                c.close()
            except OSError:
                pass
        srv.stop(close_core=True)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_port(port: int, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Server did not open port {port} within {timeout_s}s")


@pytest.mark.parametrize("script_name", ["server_async.py", "server_threaded.py"])
def test_subprocess_kill_and_restart_zero_loss(tmp_path: Path, script_name: str) -> None:
    """Kill the server process mid-exam after ACKs, restart on same WAL DB, verify 0 lost answers."""
    repo_root = Path(__file__).resolve().parent.parent
    db_path = tmp_path / f"crash_{script_name}.db"
    port = _find_free_port()

    cmd = [
        sys.executable,
        str(repo_root / script_name),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--db",
        str(db_path),
        "--flush-policy",
        "group_commit",
        "--group-commit-ms",
        "3",
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tokens: dict[str, str] = {}
    acked_questions: dict[str, set[str]] = {}

    try:
        _wait_for_port(port)
        for s_idx in range(5):
            sid = f"crash-stu-{s_idx}"
            acked_questions[sid] = set()
            with socket.create_connection(("127.0.0.1", port), timeout=3.0) as sock:
                write_frame(
                    sock,
                    {"type": "LOGIN", "seq": 1, "student_id": sid, "exam_id": "CSC340-MIDTERM"},
                )
                l_ack = read_frame(sock)
                assert l_ack is not None and l_ack["ok"] is True
                tok = l_ack["token"]
                tokens[sid] = tok

                for q_idx in range(1, 5):
                    qid = f"Q{q_idx}"
                    write_frame(
                        sock,
                        {
                            "type": "SAVE",
                            "seq": 1 + q_idx,
                            "token": tok,
                            "question_id": qid,
                            "answer": f"durable-{sid}-{qid}",
                        },
                    )
                    s_ack = read_frame(sock)
                    assert s_ack is not None and s_ack["ok"] is True
                    acked_questions[sid].add(qid)
    finally:
        # Abrupt kill (SIGKILL / TerminateProcess) without graceful shutdown!
        proc.kill()
        proc.wait(timeout=5.0)

    # Restart server on a fresh port with the exact same WAL database file.
    port2 = _find_free_port()
    cmd2 = [
        sys.executable,
        str(repo_root / script_name),
        "--host",
        "127.0.0.1",
        "--port",
        str(port2),
        "--db",
        str(db_path),
        "--flush-policy",
        "group_commit",
    ]
    proc2 = subprocess.Popen(cmd2, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        _wait_for_port(port2)
        for sid, tok in tokens.items():
            with socket.create_connection(("127.0.0.1", port2), timeout=3.0) as sock:
                write_frame(sock, {"type": "RESUME", "seq": 10, "token": tok})
                r_ack = read_frame(sock)
                assert r_ack is not None and r_ack["ok"] is True
                assert set(r_ack["saved_questions"].keys()) == acked_questions[sid]

                write_frame(sock, {"type": "SUBMIT", "seq": 11, "token": tok})
                sub_ack = read_frame(sock)
                assert sub_ack is not None and sub_ack["ok"] is True
                assert sub_ack["saved_count"] == len(acked_questions[sid])
    finally:
        proc2.terminate()
        proc2.wait(timeout=5.0)
