"""NAT-aware connection limits, token-bucket rate limiters, timeouts, and TCP socket tuning."""

from __future__ import annotations

import random
import socket
import threading
import time
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ServerLimitsConfig:
    """Configuration for connection caps, rate limits, timeouts, and TCP options."""

    max_connections: int = 2500
    max_prelogin_per_ip: int = 600
    login_rate_per_ip: float = 200.0
    login_burst_per_ip: float = 400.0
    session_rate_per_s: float = 20.0
    session_burst: float = 40.0
    max_in_flight: int = 512
    prelogin_timeout_s: float = 5.0
    read_timeout_s: float = 45.0
    idle_timeout_s: float = 60.0
    retry_after_base_ms: int = 200
    tcp_nodelay: bool = True
    so_keepalive: bool = True
    keepalive_idle_s: int = 60
    keepalive_interval_s: int = 10
    keepalive_count: int = 5
    recv_buf_bytes: int | None = None
    send_buf_bytes: int | None = None


class _TokenBucket:
    """Simple per-key token bucket."""

    __slots__ = ("rate", "capacity", "tokens", "last_ts")

    def __init__(self, rate: float, capacity: float, now: float) -> None:
        self.rate = rate
        self.capacity = capacity
        self.tokens = capacity
        self.last_ts = now

    def consume(self, now: float, amount: float = 1.0) -> bool:
        elapsed = max(0.0, now - self.last_ts)
        self.last_ts = now
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
        if self.tokens >= amount:
            self.tokens -= amount
            return True
        return False


class ConnectionLimiter:
    """Thread-safe NAT-aware connection, session, in-flight, and rate limiter."""

    def __init__(self, config: ServerLimitsConfig | None = None) -> None:
        self.config = config or ServerLimitsConfig()
        self._lock = threading.Lock()
        self._active_total = 0
        self._prelogin_by_ip: dict[str, int] = {}
        self._conn_ip: dict[int, str] = {}
        self._conn_token: dict[int, str] = {}
        self._session_conn: dict[str, int] = {}
        self._session_close_cb: dict[int, Any] = {}
        self._login_buckets: dict[str, _TokenBucket] = {}
        self._session_buckets: dict[str, _TokenBucket] = {}
        self._in_flight = 0

    def try_accept(
        self, conn_id: int, peer_ip: str, close_cb: Any = None
    ) -> tuple[bool, str | None, int | None]:
        """Attempt to admit a new TCP connection before authentication.

        Returns (allowed, error_reason, retry_after_ms).
        """
        with self._lock:
            if self._active_total >= self.config.max_connections:
                return False, "Global connection cap reached", self.jittered_retry_ms()
            ip_pre = self._prelogin_by_ip.get(peer_ip, 0)
            if ip_pre >= self.config.max_prelogin_per_ip:
                return (
                    False,
                    f"Pre-login cap reached for IP {peer_ip}",
                    self.jittered_retry_ms(),
                )
            self._active_total += 1
            self._prelogin_by_ip[peer_ip] = ip_pre + 1
            self._conn_ip[conn_id] = peer_ip
            if close_cb is not None:
                self._session_close_cb[conn_id] = close_cb
            return True, None, None

    def check_login_rate(self, peer_ip: str) -> bool:
        """Enforce loose per-IP login rate limit (NAT-friendly)."""
        now = time.monotonic()
        with self._lock:
            bucket = self._login_buckets.get(peer_ip)
            if bucket is None:
                bucket = _TokenBucket(
                    self.config.login_rate_per_ip,
                    self.config.login_burst_per_ip,
                    now,
                )
                self._login_buckets[peer_ip] = bucket
            return bucket.consume(now)

    def bind_session(self, conn_id: int, token: str) -> Any | None:
        """Promote a connection to authenticated and enforce 1 active connection per token.

        Returns the old connection's close callback (if another connection held this token)
        so the caller can close the superseded connection outside the lock.
        """
        superseded_cb = None
        with self._lock:
            # Release pre-login slot once authenticated.
            if conn_id not in self._conn_token:
                peer_ip = self._conn_ip.get(conn_id)
                if peer_ip is not None:
                    cnt = self._prelogin_by_ip.get(peer_ip, 0)
                    if cnt <= 1:
                        self._prelogin_by_ip.pop(peer_ip, None)
                    else:
                        self._prelogin_by_ip[peer_ip] = cnt - 1

            prev_conn_id = self._session_conn.get(token)
            if prev_conn_id is not None and prev_conn_id != conn_id:
                self._conn_token.pop(prev_conn_id, None)
                superseded_cb = self._session_close_cb.get(prev_conn_id)

            self._conn_token[conn_id] = token
            self._session_conn[token] = conn_id
        return superseded_cb

    def is_current_session_conn(self, conn_id: int, token: str) -> bool:
        with self._lock:
            return self._session_conn.get(token) == conn_id

    def check_session_rate(self, token: str) -> bool:
        """Enforce strict per-session request rate after login."""
        now = time.monotonic()
        with self._lock:
            bucket = self._session_buckets.get(token)
            if bucket is None:
                bucket = _TokenBucket(
                    self.config.session_rate_per_s,
                    self.config.session_burst,
                    now,
                )
                self._session_buckets[token] = bucket
            return bucket.consume(now)

    def try_enter_in_flight(self) -> bool:
        with self._lock:
            if self._in_flight >= self.config.max_in_flight:
                return False
            self._in_flight += 1
            return True

    def exit_in_flight(self) -> None:
        with self._lock:
            if self._in_flight > 0:
                self._in_flight -= 1

    def release_connection(self, conn_id: int) -> None:
        """Release all accounting state held by conn_id."""
        with self._lock:
            self._session_close_cb.pop(conn_id, None)
            peer_ip = self._conn_ip.pop(conn_id, None)
            if peer_ip is None:
                return
            self._active_total = max(0, self._active_total - 1)
            token = self._conn_token.pop(conn_id, None)
            if token is None:
                cnt = self._prelogin_by_ip.get(peer_ip, 0)
                if cnt <= 1:
                    self._prelogin_by_ip.pop(peer_ip, None)
                else:
                    self._prelogin_by_ip[peer_ip] = cnt - 1
            else:
                if self._session_conn.get(token) == conn_id:
                    self._session_conn.pop(token, None)

    def jittered_retry_ms(self) -> int:
        base = self.config.retry_after_base_ms
        return int(base * random.uniform(0.75, 1.5))

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "active_connections": self._active_total,
                "active_sessions": len(self._session_conn),
                "prelogin_ips": len(self._prelogin_by_ip),
                "in_flight": self._in_flight,
            }


def configure_listen_socket(sock: socket.socket, config: ServerLimitsConfig) -> None:
    """Apply basic options on the listening socket."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if config.recv_buf_bytes:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, config.recv_buf_bytes)
    if config.send_buf_bytes:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, config.send_buf_bytes)


def configure_client_socket(sock: socket.socket, config: ServerLimitsConfig) -> None:
    """Apply TCP_NODELAY, SO_KEEPALIVE, and platform-supported keep-alive tuning."""
    if config.tcp_nodelay:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass

    if config.recv_buf_bytes:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, config.recv_buf_bytes)
        except OSError:
            pass
    if config.send_buf_bytes:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, config.send_buf_bytes)
        except OSError:
            pass

    if config.so_keepalive:
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, config.keepalive_idle_s
                )
            if hasattr(socket, "TCP_KEEPINTVL"):
                sock.setsockopt(
                    socket.IPPROTO_TCP,
                    socket.TCP_KEEPINTVL,
                    config.keepalive_interval_s,
                )
            if hasattr(socket, "TCP_KEEPCNT"):
                sock.setsockopt(
                    socket.IPPROTO_TCP, socket.TCP_KEEPCNT, config.keepalive_count
                )
        except OSError:
            pass
