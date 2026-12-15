"""Live Online-Exam Demo Dashboard: HTTP server + real TCP protocol bridge."""

from __future__ import annotations

import argparse
import asyncio
import json
import mimetypes
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from loadgen.runner import run_load_scenario  # noqa: E402
from protocol import UnexpectedEOFError, read_frame, write_frame  # noqa: E402

STATIC_DIR = Path(__file__).resolve().parent / "static"
ALLOWED_SERVER_SCRIPTS = ("server_async.py", "server_threaded.py", "server_pool.py")
ALLOWED_FLUSH_POLICIES = ("group_commit", "per_save")


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_port(host: str, port: int, timeout_s: float = 8.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.2):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Exam server did not open {host}:{port} within {timeout_s}s")


class ExamDemoBridge:
    """Manages a real Exam Server process, persistent TCP client socket, and telemetry."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        server_script: str = "server_async.py",
        flush_policy: str = "group_commit",
        exam_duration_s: float = 300.0,
        auto_start: bool = True,
    ) -> None:
        self._lock = threading.Lock()
        self.db_path = db_path or (ROOT / "data" / "demo_exam.db")
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.server_script = server_script
        self.flush_policy = flush_policy
        self.exam_duration_s = float(exam_duration_s)

        self._proc: subprocess.Popen[bytes] | None = None
        self.server_host = "127.0.0.1"
        self.server_port = 0
        self.crash_count = 0
        self.last_crash_ts: float | None = None
        self.last_recovery_ms: float | None = None

        # Persistent TCP connection for the active demo student.
        self._sock: socket.socket | None = None
        self.token: str | None = None
        self.student_id: str | None = None
        self.exam_id: str = "CSC340-MIDTERM"
        self.client_group: str = "lab"
        self.seq: int = 0
        self.remaining_s: float = 0.0
        self.session_status: str = "DISCONNECTED"
        self.last_save_frame: dict[str, Any] | None = None

        self.wire_log: deque[dict[str, Any]] = deque(maxlen=80)
        self._burst_running = False
        self._burst_last_summary: dict[str, Any] | None = None
        self._burst_last_error: str | None = None

        if auto_start:
            self.start_server(server_script=server_script, flush_policy=flush_policy)

    def _append_log(
        self,
        *,
        direction: str,
        msg_type: str,
        seq: int,
        summary: str,
        latency_ms: float | None = None,
        ok: bool = True,
        duplicate: bool = False,
        error_code: str = "",
    ) -> None:
        self.wire_log.appendleft(
            {
                "ts": time.strftime("%H:%M:%S"),
                "direction": direction,
                "msg_type": msg_type,
                "seq": seq,
                "summary": summary,
                "latency_ms": round(latency_ms, 2) if latency_ms is not None else None,
                "ok": ok,
                "duplicate": duplicate,
                "error_code": error_code,
            }
        )

    def _close_client_socket(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    def _ensure_client_socket(self) -> socket.socket:
        if not self.is_server_alive() or self.server_port <= 0:
            raise ConnectionError("Exam server is currently offline (crashed or stopped)")
        if self._sock is None:
            sock = socket.create_connection((self.server_host, self.server_port), timeout=6.0)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self._sock = sock
            self._append_log(
                direction="TCP",
                msg_type="CONNECT",
                seq=self.seq,
                summary=f"Opened persistent TCP socket to {self.server_host}:{self.server_port} (TCP_NODELAY=1)",
            )
        return self._sock

    def is_server_alive(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def start_server(
        self,
        *,
        server_script: str | None = None,
        flush_policy: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if server_script:
                if server_script not in ALLOWED_SERVER_SCRIPTS:
                    raise ValueError(f"Unsupported server script: {server_script}")
                self.server_script = server_script
            if flush_policy:
                if flush_policy not in ALLOWED_FLUSH_POLICIES:
                    raise ValueError(f"Unsupported flush policy: {flush_policy}")
                self.flush_policy = flush_policy

            self._stop_server_locked()
            self._close_client_socket()
            port = _free_port()
            cmd = [
                sys.executable,
                str(ROOT / self.server_script),
                "--host",
                self.server_host,
                "--port",
                str(port),
                "--db",
                str(self.db_path),
                "--flush-policy",
                self.flush_policy,
                "--exam-duration",
                str(self.exam_duration_s),
                "--max-conns",
                "2500",
                "--max-prelogin-per-ip",
                "1000",
                "--login-rate-per-ip",
                "2000",
            ]
            t0 = time.perf_counter()
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            _wait_port(self.server_host, port, timeout_s=8.0)
            self.server_port = port
            if self.last_crash_ts is not None:
                self.last_recovery_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            self._append_log(
                direction="SYS",
                msg_type="SERVER_UP",
                seq=self.seq,
                summary=(
                    f"Started {self.server_script} on {self.server_host}:{port} "
                    f"(flush={self.flush_policy}, WAL=ON)"
                ),
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )
            return self.status_snapshot()

    def _stop_server_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait(timeout=3.0)
        self._proc = None

    def crash_server(self) -> dict[str, Any]:
        with self._lock:
            self._close_client_socket()
            if self._proc is not None and self._proc.poll() is None:
                pid = self._proc.pid
                self._proc.kill()
                self._proc.wait(timeout=3.0)
                self._proc = None
                self.crash_count += 1
                self.last_crash_ts = time.time()
                self._append_log(
                    direction="SYS",
                    msg_type="SIGKILL",
                    seq=self.seq,
                    summary=f"Killed server PID {pid} mid-session (ungraceful crash simulated)",
                    ok=False,
                    error_code="CRASHED",
                )
            return self.status_snapshot()

    def restart_server(self) -> dict[str, Any]:
        return self.start_server(
            server_script=self.server_script,
            flush_policy=self.flush_policy,
        )

    def _send_and_recv(self, payload: dict[str, Any]) -> tuple[dict[str, Any], float]:
        sock = self._ensure_client_socket()
        t0 = time.perf_counter()
        try:
            write_frame(sock, payload)
            resp = read_frame(sock)
            lat_ms = (time.perf_counter() - t0) * 1000.0
            if resp is None:
                self._close_client_socket()
                raise ConnectionError("Server closed connection unexpectedly")
            return resp, lat_ms
        except (OSError, UnexpectedEOFError) as exc:
            self._close_client_socket()
            raise ConnectionError(f"TCP connection lost: {exc}") from exc

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def login(self, student_id: str, exam_id: str, client_group: str = "lab") -> dict[str, Any]:
        with self._lock:
            self._close_client_socket()
            seq = self._next_seq()
            req = {
                "type": "LOGIN",
                "seq": seq,
                "student_id": student_id.strip(),
                "exam_id": exam_id.strip(),
                "client_group": client_group.strip() or "lab",
            }
            self._append_log(
                direction="TX",
                msg_type="LOGIN",
                seq=seq,
                summary=f"student={req['student_id']} exam={req['exam_id']} group={req['client_group']}",
            )
            resp, lat_ms = self._send_and_recv(req)
            if resp.get("ok"):
                self.token = str(resp["token"])
                self.student_id = req["student_id"]
                self.exam_id = req["exam_id"]
                self.client_group = req["client_group"]
                self.remaining_s = float(resp.get("remaining_s", 0.0))
                self.session_status = str(resp.get("status", "ACTIVE"))
            self._append_log(
                direction="RX",
                msg_type=str(resp.get("type", "ACK")),
                seq=int(resp.get("seq", seq)),
                summary=f"status={resp.get('status')} remaining={resp.get('remaining_s')}s",
                latency_ms=lat_ms,
                ok=bool(resp.get("ok")),
                duplicate=bool(resp.get("duplicate", False)),
                error_code=str(resp.get("error_code", "")),
            )
            return resp

    def get_paper(self) -> dict[str, Any]:
        with self._lock:
            if not self.token:
                raise ValueError("Not logged in")
            seq = self._next_seq()
            req = {"type": "GET_PAPER", "seq": seq, "token": self.token}
            self._append_log(direction="TX", msg_type="GET_PAPER", seq=seq, summary="Fetch exam questions")
            resp, lat_ms = self._send_and_recv(req)
            if resp.get("ok"):
                self.remaining_s = float(resp.get("remaining_s", self.remaining_s))
            self._append_log(
                direction="RX",
                msg_type=str(resp.get("type", "PAPER")),
                seq=int(resp.get("seq", seq)),
                summary=f"{len(resp.get('questions', []))} questions loaded",
                latency_ms=lat_ms,
                ok=bool(resp.get("ok")),
                error_code=str(resp.get("error_code", "")),
            )
            return resp

    def save_answer(self, question_id: str, answer: Any) -> dict[str, Any]:
        with self._lock:
            if not self.token:
                raise ValueError("Not logged in")
            seq = self._next_seq()
            req = {
                "type": "SAVE",
                "seq": seq,
                "token": self.token,
                "question_id": question_id,
                "answer": answer,
            }
            self.last_save_frame = dict(req)
            self._append_log(
                direction="TX",
                msg_type="SAVE",
                seq=seq,
                summary=f"{question_id}={answer!r}",
            )
            resp, lat_ms = self._send_and_recv(req)
            if resp.get("ok"):
                self.remaining_s = float(resp.get("remaining_s", self.remaining_s))
                self.session_status = str(resp.get("status", self.session_status))
            self._append_log(
                direction="RX",
                msg_type=str(resp.get("type", "ACK")),
                seq=int(resp.get("seq", seq)),
                summary=f"{question_id} durable ACK (dup={resp.get('duplicate', False)})",
                latency_ms=lat_ms,
                ok=bool(resp.get("ok")),
                duplicate=bool(resp.get("duplicate", False)),
                error_code=str(resp.get("error_code", "")),
            )
            return resp

    def replay_last_save(self) -> dict[str, Any]:
        with self._lock:
            if not self.last_save_frame:
                raise ValueError("Save at least one answer before testing idempotent replay")
            req = dict(self.last_save_frame)
            if self.token:
                req["token"] = self.token
            seq = int(req["seq"])
            self._append_log(
                direction="TX",
                msg_type="SAVE (REPLAY)",
                seq=seq,
                summary=f"Re-sending identical seq={seq} for {req['question_id']}={req['answer']!r}",
            )
            resp, lat_ms = self._send_and_recv(req)
            self._append_log(
                direction="RX",
                msg_type=str(resp.get("type", "ACK")),
                seq=seq,
                summary=f"{req['question_id']} duplicate={resp.get('duplicate')} (no duplicate write)",
                latency_ms=lat_ms,
                ok=bool(resp.get("ok")),
                duplicate=bool(resp.get("duplicate", False)),
                error_code=str(resp.get("error_code", "")),
            )
            return resp

    def heartbeat(self) -> dict[str, Any]:
        with self._lock:
            if not self.token:
                raise ValueError("Not logged in")
            seq = self._next_seq()
            req = {"type": "HEARTBEAT", "seq": seq, "token": self.token}
            resp, lat_ms = self._send_and_recv(req)
            if resp.get("ok"):
                self.remaining_s = float(resp.get("remaining_s", self.remaining_s))
                self.session_status = str(resp.get("status", self.session_status))
            self._append_log(
                direction="RX",
                msg_type="HEARTBEAT",
                seq=seq,
                summary=f"alive, remaining={resp.get('remaining_s')}s",
                latency_ms=lat_ms,
                ok=bool(resp.get("ok")),
                error_code=str(resp.get("error_code", "")),
            )
            return resp

    def resume(self, token_override: str | None = None) -> dict[str, Any]:
        with self._lock:
            tok = (token_override or self.token or "").strip()
            if not tok:
                raise ValueError("No session token available to resume")
            self._close_client_socket()
            seq = self._next_seq()
            req = {"type": "RESUME", "seq": seq, "token": tok}
            self._append_log(
                direction="TX",
                msg_type="RESUME",
                seq=seq,
                summary=f"Reconnecting with token={tok[:10]}...",
            )
            resp, lat_ms = self._send_and_recv(req)
            if resp.get("ok"):
                self.token = tok
                self.student_id = str(resp.get("student_id", self.student_id or ""))
                self.exam_id = str(resp.get("exam_id", self.exam_id))
                self.remaining_s = float(resp.get("remaining_s", 0.0))
                self.session_status = str(resp.get("status", "ACTIVE"))
            saved_cnt = len(resp.get("saved_questions", {}))
            self._append_log(
                direction="RX",
                msg_type="RESUME ACK",
                seq=seq,
                summary=f"Recovered {saved_cnt} durably saved answers, status={resp.get('status')}",
                latency_ms=lat_ms,
                ok=bool(resp.get("ok")),
                error_code=str(resp.get("error_code", "")),
            )
            return resp

    def submit(self) -> dict[str, Any]:
        with self._lock:
            if not self.token:
                raise ValueError("Not logged in")
            seq = self._next_seq()
            req = {"type": "SUBMIT", "seq": seq, "token": self.token}
            self._append_log(direction="TX", msg_type="SUBMIT", seq=seq, summary="Finalizing exam")
            resp, lat_ms = self._send_and_recv(req)
            if resp.get("ok"):
                self.remaining_s = float(resp.get("remaining_s", 0.0))
                self.session_status = str(resp.get("status", "SUBMITTED"))
            self._append_log(
                direction="RX",
                msg_type="SUBMIT ACK",
                seq=seq,
                summary=f"status={resp.get('status')} saved_count={resp.get('saved_count')}",
                latency_ms=lat_ms,
                ok=bool(resp.get("ok")),
                duplicate=bool(resp.get("duplicate", False)),
                error_code=str(resp.get("error_code", "")),
            )
            # Client closes TCP connection first after SUBMIT ACK so TIME_WAIT stays off server.
            self._close_client_socket()
            self._append_log(
                direction="TCP",
                msg_type="FIN_CLOSE",
                seq=seq,
                summary="Client closed socket first after SUBMIT ACK (TIME_WAIT kept off server)",
            )
            return resp

    def reset_demo_client(self) -> dict[str, Any]:
        with self._lock:
            self._close_client_socket()
            self.token = None
            self.student_id = None
            self.seq = 0
            self.remaining_s = 0.0
            self.session_status = "DISCONNECTED"
            self.last_save_frame = None
            return self.status_snapshot()

    def trigger_load_burst(self, clients: int = 30, saves: int = 3) -> dict[str, Any]:
        with self._lock:
            if not self.is_server_alive():
                raise ConnectionError("Start or restart the server before launching a load burst")
            if self._burst_running:
                return {"started": False, "message": "Load burst already in progress"}
            self._burst_running = True
            self._burst_last_error = None
            host = self.server_host
            port = self.server_port

        def _bg() -> None:
            try:
                summary = asyncio.run(
                    run_load_scenario(
                        host=host,
                        port=port,
                        clients=max(1, min(clients, 200)),
                        mode="full_exam",
                        burst_window_s=1.5,
                        num_saves=max(1, min(saves, 10)),
                        disconnect_prob=0.05,
                        slow_ratio=0.0,
                        max_concurrency=64,
                        csv_out=None,
                    )
                )
                with self._lock:
                    self._burst_last_summary = summary
                    self._append_log(
                        direction="SYS",
                        msg_type="LOAD_BURST",
                        seq=self.seq,
                        summary=(
                            f"Burst complete: {summary['submitted_clients']}/{summary['clients']} "
                            f"submitted, {summary['ok_records']} OK ops, {summary['total_reconnects']} reconnects"
                        ),
                    )
            except Exception as exc:
                with self._lock:
                    self._burst_last_error = str(exc)
            finally:
                with self._lock:
                    self._burst_running = False

        threading.Thread(target=_bg, daemon=True).start()
        return {"started": True, "clients": clients, "saves": saves}

    def _read_db_telemetry(self) -> dict[str, Any]:
        if not self.db_path.exists():
            return {
                "journal_mode": "unknown",
                "sessions": 0,
                "submitted": 0,
                "total_saved_rows": 0,
                "latest_answers": 0,
            }
        try:
            conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                jm = conn.execute("PRAGMA journal_mode;").fetchone()
                sessions = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
                submitted = int(
                    conn.execute("SELECT COUNT(*) FROM sessions WHERE status='SUBMITTED'").fetchone()[0]
                )
                total_rows = int(conn.execute("SELECT COUNT(*) FROM answers").fetchone()[0])
                latest_rows = int(conn.execute("SELECT COUNT(*) FROM latest_answers").fetchone()[0])
                return {
                    "journal_mode": str(jm[0]).upper() if jm else "WAL",
                    "sessions": sessions,
                    "submitted": submitted,
                    "total_saved_rows": total_rows,
                    "latest_answers": latest_rows,
                }
            finally:
                conn.close()
        except sqlite3.Error:
            return {
                "journal_mode": "WAL",
                "sessions": 0,
                "submitted": 0,
                "total_saved_rows": 0,
                "latest_answers": 0,
            }

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "server": {
                "alive": self.is_server_alive(),
                "pid": self._proc.pid if self.is_server_alive() and self._proc else None,
                "host": self.server_host,
                "port": self.server_port,
                "script": self.server_script,
                "flush_policy": self.flush_policy,
                "crash_count": self.crash_count,
                "last_recovery_ms": self.last_recovery_ms,
                "db_path": str(self.db_path),
            },
            "client": {
                "tcp_connected": self._sock is not None,
                "token": self.token,
                "student_id": self.student_id,
                "exam_id": self.exam_id,
                "group": self.client_group,
                "seq": self.seq,
                "remaining_s": self.remaining_s,
                "status": self.session_status,
                "has_last_save": self.last_save_frame is not None,
            },
            "db": self._read_db_telemetry(),
            "burst": {
                "running": self._burst_running,
                "last_summary": self._burst_last_summary,
                "last_error": self._burst_last_error,
            },
            "wire_log": list(self.wire_log),
        }

    def close(self) -> None:
        with self._lock:
            self._close_client_socket()
            self._stop_server_locked()


def make_handler(bridge: ExamDemoBridge) -> type[BaseHTTPRequestHandler]:
    """Bind a ThreadingHTTPServer request handler class to the given bridge instance."""

    class DemoHTTPHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, data: dict[str, Any]) -> None:
            body = json.dumps(data).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            if path == "/api/status":
                self._send_json(HTTPStatus.OK, bridge.status_snapshot())
                return

            rel = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
            target = (STATIC_DIR / rel).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Not found"})
                return

            content = target.read_bytes()
            ctype, _ = mimetypes.guess_type(str(target))
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            try:
                body = self._read_json()
                if path == "/api/server/start":
                    res = bridge.start_server(
                        server_script=body.get("script"),
                        flush_policy=body.get("flush_policy"),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "state": res})
                elif path == "/api/server/crash":
                    self._send_json(HTTPStatus.OK, {"ok": True, "state": bridge.crash_server()})
                elif path == "/api/server/restart":
                    self._send_json(HTTPStatus.OK, {"ok": True, "state": bridge.restart_server()})
                elif path == "/api/login":
                    resp = bridge.login(
                        student_id=str(body.get("student_id", "student-01")),
                        exam_id=str(body.get("exam_id", "CSC340-MIDTERM")),
                        client_group=str(body.get("group", "lab")),
                    )
                    self._send_json(HTTPStatus.OK, {"response": resp, "state": bridge.status_snapshot()})
                elif path == "/api/paper":
                    resp = bridge.get_paper()
                    self._send_json(HTTPStatus.OK, {"response": resp, "state": bridge.status_snapshot()})
                elif path == "/api/save":
                    resp = bridge.save_answer(
                        question_id=str(body["question_id"]),
                        answer=body["answer"],
                    )
                    self._send_json(HTTPStatus.OK, {"response": resp, "state": bridge.status_snapshot()})
                elif path == "/api/replay-last":
                    resp = bridge.replay_last_save()
                    self._send_json(HTTPStatus.OK, {"response": resp, "state": bridge.status_snapshot()})
                elif path == "/api/heartbeat":
                    resp = bridge.heartbeat()
                    self._send_json(HTTPStatus.OK, {"response": resp, "state": bridge.status_snapshot()})
                elif path == "/api/resume":
                    resp = bridge.resume(token_override=body.get("token"))
                    self._send_json(HTTPStatus.OK, {"response": resp, "state": bridge.status_snapshot()})
                elif path == "/api/submit":
                    resp = bridge.submit()
                    self._send_json(HTTPStatus.OK, {"response": resp, "state": bridge.status_snapshot()})
                elif path == "/api/load-burst":
                    res = bridge.trigger_load_burst(
                        clients=int(body.get("clients", 30)),
                        saves=int(body.get("saves", 3)),
                    )
                    self._send_json(HTTPStatus.OK, {"ok": True, "burst": res, "state": bridge.status_snapshot()})
                elif path == "/api/reset-demo":
                    self._send_json(HTTPStatus.OK, {"ok": True, "state": bridge.reset_demo_client()})
                else:
                    self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Unknown endpoint"})
            except (ConnectionError, ValueError, KeyError) as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"ok": False, "error": str(exc), "state": bridge.status_snapshot()},
                )
            except Exception as exc:
                self._send_json(
                    HTTPStatus.INTERNAL_SERVER_ERROR,
                    {"ok": False, "error": str(exc), "state": bridge.status_snapshot()},
                )

    return DemoHTTPHandler


def create_demo_http_server(
    bridge: ExamDemoBridge, *, host: str = "127.0.0.1", port: int = 8080
) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), make_handler(bridge))


def main() -> None:
    parser = argparse.ArgumentParser(description="Live Online-Exam Demo Dashboard")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default="data/demo_exam.db")
    parser.add_argument(
        "--server-script",
        default="server_async.py",
        choices=ALLOWED_SERVER_SCRIPTS,
    )
    parser.add_argument(
        "--flush-policy",
        default="group_commit",
        choices=ALLOWED_FLUSH_POLICIES,
    )
    parser.add_argument("--exam-duration", type=float, default=300.0)
    args = parser.parse_args()

    bridge = ExamDemoBridge(
        db_path=Path(args.db),
        server_script=args.server_script,
        flush_policy=args.flush_policy,
        exam_duration_s=args.exam_duration,
    )
    httpd = create_demo_http_server(bridge, host=args.host, port=args.port)
    print(f"Exam Demo Dashboard running at http://{args.host}:{args.port}")
    print(f"Connected to {bridge.server_script} at {bridge.server_host}:{bridge.server_port} (db={bridge.db_path})")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down Exam Demo Dashboard...")
    finally:
        httpd.server_close()
        bridge.close()


if __name__ == "__main__":
    main()
