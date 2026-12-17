"""Shared request dispatch, runtime container, and CLI argument parsing for V1/V2/V3 servers."""

from __future__ import annotations

import argparse
import itertools
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from limits import ConnectionLimiter, ServerLimitsConfig
from metrics import MetricsCollector
from protocol import (
    ERR_BAD_REQUEST,
    ERR_BUSY,
    ERR_INTERNAL,
    ERR_RATE_LIMITED,
    MSG_GET_PAPER,
    MSG_HEARTBEAT,
    MSG_LOGIN,
    MSG_RESUME,
    MSG_SAVE,
    MSG_SUBMIT,
    ProtocolError,
    make_error,
    validate_request,
)
from session import SessionManager
from store import ExamStore, FlushPolicy, WriteQueueFullError

logger = logging.getLogger("exam_server")


@dataclass
class ConnectionContext:
    """Per-TCP-connection state tracked by V1, V2, and V3 handlers."""

    conn_id: int
    peer_ip: str
    authenticated: bool = False
    token: str | None = None
    student_id: str = "anonymous"
    client_group: str = "unknown"


class ExamServerCore:
    """Shared service container bundling store, session manager, limiter, and metrics."""

    def __init__(
        self,
        *,
        db_path: str | Path = "exam.db",
        flush_policy: FlushPolicy = "group_commit",
        group_commit_ms: float = 5.0,
        group_commit_max_batch: int = 512,
        max_write_queue: int = 0,
        exam_id: str = "CSC340-MIDTERM",
        exam_duration_s: float = 300.0,
        submit_grace_s: float = 0.0,
        limits_config: ServerLimitsConfig | None = None,
        metrics_csv: str | Path | None = None,
    ) -> None:
        self.limits_config = limits_config or ServerLimitsConfig()
        self.store = ExamStore(
            db_path,
            flush_policy=flush_policy,
            group_commit_ms=group_commit_ms,
            group_commit_max_batch=group_commit_max_batch,
            max_write_queue=max_write_queue,
        )
        self.sessions = SessionManager(
            self.store,
            default_exam_id=exam_id,
            default_duration_s=exam_duration_s,
            submit_grace_s=submit_grace_s,
        )
        self.limiter = ConnectionLimiter(self.limits_config)
        self.metrics = MetricsCollector(metrics_csv)
        self._conn_seq = itertools.count(1)

    def next_conn_id(self) -> int:
        return next(self._conn_seq)

    def handle_message(
        self,
        ctx: ConnectionContext,
        msg: dict[str, Any],
    ) -> dict[str, Any]:
        """Validate, rate-limit, dispatch one request frame, and record metrics."""
        start = time.perf_counter()
        req_type = str(msg.get("type", "UNKNOWN"))
        seq = msg.get("seq", 0)
        if not isinstance(seq, int) or isinstance(seq, bool):
            seq = 0

        if not self.limiter.try_enter_in_flight():
            resp = make_error(
                ERR_BUSY,
                "Server in-flight capacity reached",
                seq=seq,
                retry_after_ms=self.limiter.jittered_retry_ms(),
            )
            self._record(ctx, req_type, start, resp)
            return resp

        self.metrics.inc_in_flight(1)
        try:
            resp = self._dispatch(ctx, msg)
        except WriteQueueFullError:
            resp = make_error(
                ERR_BUSY,
                "Durable write queue saturated",
                seq=seq,
                retry_after_ms=self.limiter.jittered_retry_ms(),
            )
        except ProtocolError as exc:
            resp = make_error(exc.code, exc.message, seq=exc.seq)
        except Exception as exc:
            logger.exception("Unhandled error handling %s", req_type)
            resp = make_error(ERR_INTERNAL, f"Internal error: {exc}", seq=seq)
        finally:
            self.metrics.inc_in_flight(-1)
            self.limiter.exit_in_flight()

        self._record(ctx, req_type, start, resp)
        return resp

    def _dispatch(self, ctx: ConnectionContext, msg: dict[str, Any]) -> dict[str, Any]:
        msg_type, seq = validate_request(msg)

        if msg_type == MSG_LOGIN:
            if not self.limiter.check_login_rate(ctx.peer_ip):
                return make_error(
                    ERR_BUSY,
                    "Pre-login rate limit exceeded for IP",
                    seq=seq,
                    retry_after_ms=self.limiter.jittered_retry_ms(),
                )
            student_id = str(msg["student_id"]).strip()
            exam_id = str(msg["exam_id"]).strip()
            group = str(msg.get("client_group") or "default")
            resp, token = self.sessions.login(
                student_id, exam_id, seq, client_group=group
            )
            ctx.authenticated = True
            ctx.token = token
            ctx.student_id = student_id
            ctx.client_group = group
            superseded_cb = self.limiter.bind_session(ctx.conn_id, token)
            self._close_superseded(superseded_cb)
            return resp

        token = str(msg["token"]).strip()

        if msg_type == MSG_RESUME:
            if not self.limiter.check_login_rate(ctx.peer_ip):
                return make_error(
                    ERR_BUSY,
                    "Resume rate limit exceeded for IP",
                    seq=seq,
                    retry_after_ms=self.limiter.jittered_retry_ms(),
                )
            resp = self.sessions.resume(token, seq)
            if resp.get("ok"):
                ctx.authenticated = True
                ctx.token = token
                ctx.student_id = str(resp.get("student_id", ctx.student_id))
                superseded_cb = self.limiter.bind_session(ctx.conn_id, token)
                self._close_superseded(superseded_cb)
            return resp

        # All other commands require per-session rate check.
        if not self.limiter.check_session_rate(token):
            return make_error(
                ERR_RATE_LIMITED,
                "Per-session request rate exceeded",
                seq=seq,
                retry_after_ms=self.limiter.jittered_retry_ms(),
            )

        # Ensure connection is bound to this token if it arrived directly on a new socket.
        if ctx.token != token:
            session_row = self.store.get_session(token)
            if session_row is not None:
                ctx.authenticated = True
                ctx.token = token
                ctx.student_id = str(session_row["student_id"])
                ctx.client_group = str(session_row.get("client_group") or "default")
                superseded_cb = self.limiter.bind_session(ctx.conn_id, token)
                self._close_superseded(superseded_cb)

        if msg_type == MSG_GET_PAPER:
            return self.sessions.get_paper(token, seq)
        if msg_type == MSG_SAVE:
            question_id = str(msg["question_id"]).strip()
            return self.sessions.save_answer(token, question_id, seq, msg["answer"])
        if msg_type == MSG_HEARTBEAT:
            return self.sessions.heartbeat(token, seq)
        if msg_type == MSG_SUBMIT:
            return self.sessions.submit(token, seq)

        return make_error(ERR_BAD_REQUEST, f"Unsupported request {msg_type}", seq=seq)

    @staticmethod
    def _close_superseded(close_cb: Callable[[], None] | None) -> None:
        if close_cb is not None:
            try:
                close_cb()
            except Exception:
                pass

    def _record(
        self,
        ctx: ConnectionContext,
        req_type: str,
        start: float,
        resp: dict[str, Any],
    ) -> None:
        latency_ms = (time.perf_counter() - start) * 1000.0
        ok = bool(resp.get("ok", False))
        error_code = "" if ok else str(resp.get("error_code", ""))
        duplicate = bool(resp.get("duplicate", False))
        self.metrics.record_request(
            client_id=ctx.student_id,
            group=ctx.client_group,
            request_type=req_type,
            latency_ms=latency_ms,
            ok=ok,
            error_code=error_code,
            duplicate=duplicate,
        )

    def close(self) -> None:
        self.metrics.close()
        self.store.close()


def build_common_arg_parser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--host", default="0.0.0.0", help="Bind address")
    parser.add_argument("--port", type=int, default=9000, help="TCP listen port")
    parser.add_argument("--db", default="exam.db", help="SQLite WAL database path")
    parser.add_argument(
        "--flush-policy",
        choices=("per_save", "group_commit"),
        default="group_commit",
        help="Durability flush policy (group_commit commits all batches with synchronous=FULL)",
    )
    parser.add_argument(
        "--group-commit-ms",
        type=float,
        default=5.0,
        help="Group commit batching window in milliseconds",
    )
    parser.add_argument(
        "--group-commit-max-batch",
        type=int,
        default=512,
        help="Maximum writes per group-commit fsync batch",
    )
    parser.add_argument(
        "--max-write-queue",
        type=int,
        default=0,
        help="Bounded durable write queue capacity (0 = unbounded)",
    )
    parser.add_argument("--exam-id", default="CSC340-MIDTERM", help="Default exam ID")
    parser.add_argument(
        "--exam-duration",
        type=float,
        default=300.0,
        help="Authoritative exam duration in seconds",
    )
    parser.add_argument("--backlog", type=int, default=1024, help="listen() backlog")
    parser.add_argument("--max-conns", type=int, default=2500, help="Global connection cap")
    parser.add_argument(
        "--max-prelogin-per-ip",
        type=int,
        default=600,
        help="Loose pre-login per-IP cap (NAT-friendly)",
    )
    parser.add_argument(
        "--max-in-flight",
        type=int,
        default=512,
        help="Max concurrent in-flight requests",
    )
    parser.add_argument(
        "--prelogin-timeout",
        type=float,
        default=5.0,
        help="Seconds allowed before first valid LOGIN/RESUME",
    )
    parser.add_argument(
        "--read-timeout",
        type=float,
        default=45.0,
        help="Read timeout in seconds after authentication",
    )
    parser.add_argument(
        "--no-nodelay",
        action="store_true",
        help="Disable TCP_NODELAY (for Nagle experiments)",
    )
    parser.add_argument(
        "--no-keepalive",
        action="store_true",
        help="Disable SO_KEEPALIVE",
    )
    parser.add_argument(
        "--keepalive-idle",
        type=int,
        default=60,
        help="TCP_KEEPIDLE seconds before first probe",
    )
    parser.add_argument(
        "--keepalive-interval",
        type=int,
        default=10,
        help="TCP_KEEPINTVL seconds between probes",
    )
    parser.add_argument(
        "--keepalive-count",
        type=int,
        default=5,
        help="TCP_KEEPCNT unacknowledged probes before drop",
    )
    parser.add_argument(
        "--session-rate",
        type=float,
        default=20.0,
        help="Per-session requests/sec limit after login",
    )
    parser.add_argument(
        "--login-rate-per-ip",
        type=float,
        default=200.0,
        help="Pre-login requests/sec limit per IP",
    )
    parser.add_argument("--recv-buf", type=int, default=None, help="SO_RCVBUF bytes")
    parser.add_argument("--send-buf", type=int, default=None, help="SO_SNDBUF bytes")
    parser.add_argument("--metrics-csv", default=None, help="Optional CSV output path")
    parser.add_argument("--log-level", default="INFO", help="Logging level")
    return parser


def core_from_args(args: argparse.Namespace) -> ExamServerCore:
    limits = ServerLimitsConfig(
        max_connections=args.max_conns,
        max_prelogin_per_ip=args.max_prelogin_per_ip,
        login_rate_per_ip=args.login_rate_per_ip,
        session_rate_per_s=args.session_rate,
        max_in_flight=args.max_in_flight,
        prelogin_timeout_s=args.prelogin_timeout,
        read_timeout_s=args.read_timeout,
        tcp_nodelay=not args.no_nodelay,
        so_keepalive=not args.no_keepalive,
        keepalive_idle_s=args.keepalive_idle,
        keepalive_interval_s=args.keepalive_interval,
        keepalive_count=args.keepalive_count,
        recv_buf_bytes=args.recv_buf,
        send_buf_bytes=args.send_buf,
    )
    return ExamServerCore(
        db_path=args.db,
        flush_policy=args.flush_policy,
        group_commit_ms=args.group_commit_ms,
        group_commit_max_batch=args.group_commit_max_batch,
        max_write_queue=args.max_write_queue,
        exam_id=args.exam_id,
        exam_duration_s=args.exam_duration,
        limits_config=limits,
        metrics_csv=args.metrics_csv,
    )
