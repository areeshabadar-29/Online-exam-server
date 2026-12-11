"""Asyncio exam client simulator supporting full exam lifecycle, retries, slow clients, and E4 modes."""

from __future__ import annotations

import asyncio
import random
import socket
import time
from dataclasses import dataclass, field
from typing import Any

from loadgen.behaviors import (
    compute_backoff_s,
    exponential_think_time,
    generate_answer,
    jittered_interval,
)
from protocol import (
    ERR_ALREADY_SUBMITTED,
    ERR_BUSY,
    ERR_EXPIRED,
    ERR_RATE_LIMITED,
    MSG_GET_PAPER,
    MSG_HEARTBEAT,
    MSG_LOGIN,
    MSG_RESUME,
    MSG_SAVE,
    MSG_SUBMIT,
    ProtocolError,
    UnexpectedEOFError,
    async_read_frame,
    async_write_frame,
    encode_frame,
)


@dataclass(frozen=True)
class ClientConfig:
    """Configuration for a simulated student client."""

    host: str = "127.0.0.1"
    port: int = 9000
    exam_id: str = "CSC340-MIDTERM"
    group: str = "lab"
    seed: int = 42
    source_ip: str | None = None
    tcp_nodelay: bool = True
    recv_buf_bytes: int | None = None
    send_buf_bytes: int | None = None
    persistent: bool = True
    close_mode: str = "client"  # "client" (normal) or "server" (E4 comparison)
    autosave_interval_s: float = 30.0
    heartbeat_interval_s: float = 15.0
    think_time_mean_s: float = 0.0
    num_saves: int = 3
    answer_min_bytes: int = 200
    answer_max_bytes: int = 2048
    disconnect_prob: float = 0.05
    slow_client: bool = False
    slow_bps: float = 8.0
    max_retries: int = 4
    base_backoff_ms: int = 150
    request_timeout_s: float = 10.0
    connect_timeout_s: float = 10.0
    simulate_lost_ack_prob: float = 0.0
    emulated_rtt_ms: float = 0.0  # Optional local-mode delay when tc is unavailable


@dataclass
class RequestRecord:
    """Matches metrics.py CSV_COLUMNS exactly."""

    timestamp: float
    client_id: str
    group: str
    request_type: str
    latency_ms: float
    result: str
    error_code: str = ""
    duplicate: int = 0

    def to_csv_row(self) -> list[Any]:
        return [
            f"{self.timestamp:.6f}",
            self.client_id,
            self.group,
            self.request_type,
            f"{self.latency_ms:.3f}",
            self.result,
            self.error_code,
            self.duplicate,
        ]


@dataclass
class ClientResult:
    """Summary of one simulated student's session."""

    student_id: str
    group: str
    completed: bool
    submitted: bool
    handshakes: int
    reconnects: int
    bytes_sent: int
    bytes_recv: int
    acknowledged_saves: dict[str, tuple[int, str]] = field(default_factory=dict)
    records: list[RequestRecord] = field(default_factory=list)
    failure_reason: str = ""


class ExamClient:
    """Protocol-compliant exam client with idempotent retries, RESUME, and E4/E7 modes."""

    def __init__(self, student_id: str, config: ClientConfig) -> None:
        self.student_id = student_id
        self.config = config
        self.rng = random.Random(config.seed)
        self.token: str | None = None
        self.seq = 0
        self.handshakes = 0
        self.reconnects = 0
        self.bytes_sent = 0
        self.bytes_recv = 0
        self.acknowledged_saves: dict[str, tuple[int, str]] = {}
        self.records: list[RequestRecord] = []
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    def _next_seq(self) -> int:
        self.seq += 1
        return self.seq

    def _configure_socket(self, sock: socket.socket | None) -> None:
        if sock is None:
            return
        try:
            sock.setsockopt(
                socket.IPPROTO_TCP,
                socket.TCP_NODELAY,
                1 if self.config.tcp_nodelay else 0,
            )
        except OSError:
            pass
        if self.config.recv_buf_bytes is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.config.recv_buf_bytes)
            except OSError:
                pass
        if self.config.send_buf_bytes is not None:
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self.config.send_buf_bytes)
            except OSError:
                pass

    async def connect(self) -> bool:
        """Open a TCP connection (optionally bound to source_ip) and log CONNECT timing."""
        await self.close()
        local_addr = (self.config.source_ip, 0) if self.config.source_ip else None
        t0 = time.perf_counter()
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    self.config.host,
                    self.config.port,
                    local_addr=local_addr,
                ),
                timeout=self.config.connect_timeout_s,
            )
        except Exception as exc:
            lat_ms = (time.perf_counter() - t0) * 1000.0
            self.records.append(
                RequestRecord(
                    timestamp=time.time(),
                    client_id=self.student_id,
                    group=self.config.group,
                    request_type="CONNECT",
                    latency_ms=lat_ms,
                    result="error",
                    error_code=type(exc).__name__,
                )
            )
            return False

        lat_ms = (time.perf_counter() - t0) * 1000.0
        self.handshakes += 1
        self._configure_socket(writer.get_extra_info("socket"))
        self._reader = reader
        self._writer = writer
        self.records.append(
            RequestRecord(
                timestamp=time.time(),
                client_id=self.student_id,
                group=self.config.group,
                request_type="CONNECT",
                latency_ms=lat_ms,
                result="ok",
            )
        )
        return True

    async def close(self) -> None:
        if self._writer is not None:
            try:
                self._writer.close()
                await self._writer.wait_closed()
            except Exception:
                pass
            finally:
                self._writer = None
                self._reader = None

    async def _send_slow(self, raw: bytes) -> None:
        assert self._writer is not None
        bps = max(1.0, self.config.slow_bps)
        chunk_size = max(1, int(min(16, bps)))
        delay = chunk_size / bps
        for i in range(0, len(raw), chunk_size):
            self._writer.write(raw[i : i + chunk_size])
            await self._writer.drain()
            await asyncio.sleep(delay)

    async def _round_trip_once(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send one framed request and wait for one framed response."""
        if self._reader is None or self._writer is None:
            ok = await self.connect()
            if not ok:
                raise ConnectionError("TCP connect failed")

        assert self._reader is not None and self._writer is not None
        if self.config.emulated_rtt_ms > 0.0:
            await asyncio.sleep(self.config.emulated_rtt_ms / 1000.0)

        raw = encode_frame(payload)
        self.bytes_sent += len(raw)
        if self.config.slow_client:
            await self._send_slow(raw)
        else:
            await async_write_frame(self._writer, payload)

        resp = await asyncio.wait_for(
            async_read_frame(self._reader),
            timeout=self.config.request_timeout_s,
        )
        if resp is None:
            raise UnexpectedEOFError("Server closed connection cleanly")
        self.bytes_recv += len(encode_frame(resp))
        return resp

    async def send_with_retry(
        self,
        req_type: str,
        build_payload: dict[str, Any],
        *,
        allow_lost_ack_sim: bool = False,
    ) -> dict[str, Any]:
        """Send request, retrying on BUSY / disconnect / lost ACK with exact same seq."""
        last_error = "UNKNOWN"
        for attempt in range(self.config.max_retries + 1):
            if not self.config.persistent:
                await self.close()

            if self._writer is None:
                connected = await self.connect()
                if not connected:
                    last_error = "CONNECT_FAILED"
                    if attempt < self.config.max_retries:
                        await asyncio.sleep(
                            compute_backoff_s(
                                attempt,
                                base_ms=self.config.base_backoff_ms,
                                rng=self.rng,
                            )
                        )
                        continue
                    break

            t0 = time.perf_counter()
            try:
                resp = await self._round_trip_once(build_payload)
            except (
                OSError,
                asyncio.TimeoutError,
                UnexpectedEOFError,
                ProtocolError,
                ConnectionError,
            ) as exc:
                lat_ms = (time.perf_counter() - t0) * 1000.0
                last_error = type(exc).__name__
                self.records.append(
                    RequestRecord(
                        timestamp=time.time(),
                        client_id=self.student_id,
                        group=self.config.group,
                        request_type=req_type,
                        latency_ms=lat_ms,
                        result="error",
                        error_code=last_error,
                    )
                )
                await self.close()
                if attempt < self.config.max_retries:
                    await asyncio.sleep(
                        compute_backoff_s(
                            attempt,
                            base_ms=self.config.base_backoff_ms,
                            rng=self.rng,
                        )
                    )
                    continue
                raise

            lat_ms = (time.perf_counter() - t0) * 1000.0

            # Optional simulated lost ACK: discard response and retry same seq to verify idempotency.
            if (
                allow_lost_ack_sim
                and self.config.simulate_lost_ack_prob > 0.0
                and attempt == 0
                and self.rng.random() < self.config.simulate_lost_ack_prob
            ):
                self.records.append(
                    RequestRecord(
                        timestamp=time.time(),
                        client_id=self.student_id,
                        group=self.config.group,
                        request_type=req_type,
                        latency_ms=lat_ms,
                        result="error",
                        error_code="SIM_LOST_ACK",
                    )
                )
                await asyncio.sleep(
                    compute_backoff_s(attempt, base_ms=self.config.base_backoff_ms, rng=self.rng)
                )
                continue

            ok = bool(resp.get("ok", False))
            err_code = "" if ok else str(resp.get("error_code", "ERROR"))
            dup = int(bool(resp.get("duplicate", False)))
            self.records.append(
                RequestRecord(
                    timestamp=time.time(),
                    client_id=self.student_id,
                    group=self.config.group,
                    request_type=req_type,
                    latency_ms=lat_ms,
                    result="ok" if ok else "error",
                    error_code=err_code,
                    duplicate=dup,
                )
            )

            if ok:
                if not self.config.persistent:
                    await self.close()
                return resp

            last_error = err_code
            if err_code in (ERR_BUSY, ERR_RATE_LIMITED) and attempt < self.config.max_retries:
                if err_code == ERR_BUSY:
                    await self.close()
                retry_ms = resp.get("retry_after_ms")
                await asyncio.sleep(
                    compute_backoff_s(
                        attempt,
                        base_ms=self.config.base_backoff_ms,
                        retry_after_ms=int(retry_ms) if isinstance(retry_ms, int) else None,
                        rng=self.rng,
                    )
                )
                continue

            if not self.config.persistent:
                await self.close()
            return resp

        raise RuntimeError(f"{req_type} failed after retries ({last_error})")

    async def login(self) -> dict[str, Any]:
        seq = self._next_seq()
        resp = await self.send_with_retry(
            MSG_LOGIN,
            {
                "type": MSG_LOGIN,
                "seq": seq,
                "student_id": self.student_id,
                "exam_id": self.config.exam_id,
                "client_group": self.config.group,
            },
        )
        if resp.get("ok") and "token" in resp:
            self.token = str(resp["token"])
        return resp

    async def get_paper(self) -> dict[str, Any]:
        assert self.token is not None
        seq = self._next_seq()
        return await self.send_with_retry(
            MSG_GET_PAPER,
            {"type": MSG_GET_PAPER, "seq": seq, "token": self.token},
        )

    async def save_answer(self, question_id: str, answer: str) -> dict[str, Any]:
        assert self.token is not None
        seq = self._next_seq()
        resp = await self.send_with_retry(
            MSG_SAVE,
            {
                "type": MSG_SAVE,
                "seq": seq,
                "token": self.token,
                "question_id": question_id,
                "answer": answer,
            },
            allow_lost_ack_sim=True,
        )
        if resp.get("ok"):
            self.acknowledged_saves[question_id] = (seq, answer)
        return resp

    async def heartbeat(self) -> dict[str, Any]:
        assert self.token is not None
        seq = self._next_seq()
        return await self.send_with_retry(
            MSG_HEARTBEAT,
            {"type": MSG_HEARTBEAT, "seq": seq, "token": self.token},
        )

    async def resume(self) -> dict[str, Any]:
        assert self.token is not None
        seq = self._next_seq()
        return await self.send_with_retry(
            MSG_RESUME,
            {"type": MSG_RESUME, "seq": seq, "token": self.token},
        )

    async def submit(self) -> dict[str, Any]:
        assert self.token is not None
        seq = self._next_seq()
        resp = await self.send_with_retry(
            MSG_SUBMIT,
            {"type": MSG_SUBMIT, "seq": seq, "token": self.token},
            allow_lost_ack_sim=True,
        )
        if self.config.close_mode == "client":
            # Normal protocol rule: client closes first after SUBMIT ACK so TIME_WAIT stays client-side.
            await self.close()
        else:
            # E4 comparison mode: wait briefly for peer/server to close or timeout.
            try:
                if self._reader is not None:
                    await asyncio.wait_for(self._reader.read(1), timeout=0.1)
            except Exception:
                pass
            await self.close()
        return resp

    async def run_full_exam(self, *, start_delay_s: float = 0.0) -> ClientResult:
        """Run LOGIN -> GET_PAPER -> SAVE/HEARTBEAT (with disconnects/RESUME) -> SUBMIT."""
        if start_delay_s > 0.0:
            await asyncio.sleep(start_delay_s)

        submitted = False
        failure = ""
        try:
            login_resp = await self.login()
            if not login_resp.get("ok"):
                return ClientResult(
                    student_id=self.student_id,
                    group=self.config.group,
                    completed=False,
                    submitted=False,
                    handshakes=self.handshakes,
                    reconnects=self.reconnects,
                    bytes_sent=self.bytes_sent,
                    bytes_recv=self.bytes_recv,
                    acknowledged_saves=dict(self.acknowledged_saves),
                    records=list(self.records),
                    failure_reason=str(login_resp.get("error_code", "LOGIN_FAILED")),
                )

            paper_resp = await self.get_paper()
            questions = paper_resp.get("questions") or [{"id": f"Q{i}"} for i in range(1, 6)]

            for i in range(self.config.num_saves):
                if self.config.think_time_mean_s > 0.0:
                    await asyncio.sleep(exponential_think_time(self.config.think_time_mean_s, self.rng))

                if self.config.autosave_interval_s > 0.0:
                    await asyncio.sleep(jittered_interval(self.config.autosave_interval_s, 0.2, self.rng))

                # Optional random disconnect + exponential backoff + RESUME
                if (
                    self.config.persistent
                    and self.config.disconnect_prob > 0.0
                    and self.rng.random() < self.config.disconnect_prob
                ):
                    await self.close()
                    self.reconnects += 1
                    await asyncio.sleep(
                        compute_backoff_s(0, base_ms=self.config.base_backoff_ms, rng=self.rng)
                    )
                    res = await self.resume()
                    if not res.get("ok") and res.get("error_code") == ERR_EXPIRED:
                        break

                q_item = questions[i % len(questions)]
                qid = str(q_item.get("question_id") or q_item.get("id") or f"Q{i + 1}")
                ans = generate_answer(
                    self.rng,
                    min_bytes=self.config.answer_min_bytes,
                    max_bytes=self.config.answer_max_bytes,
                )
                save_resp = await self.save_answer(qid, ans)
                if not save_resp.get("ok") and save_resp.get("error_code") in (
                    ERR_EXPIRED,
                    ERR_ALREADY_SUBMITTED,
                ):
                    break

                if self.config.heartbeat_interval_s > 0.0 and (i % 2 == 0):
                    await asyncio.sleep(self.config.heartbeat_interval_s)
                    await self.heartbeat()

            sub_resp = await self.submit()
            submitted = bool(sub_resp.get("ok"))
            if not submitted:
                failure = str(sub_resp.get("error_code", "SUBMIT_FAILED"))
        except Exception as exc:
            failure = str(exc) or type(exc).__name__
        finally:
            await self.close()

        return ClientResult(
            student_id=self.student_id,
            group=self.config.group,
            completed=submitted,
            submitted=submitted,
            handshakes=self.handshakes,
            reconnects=self.reconnects,
            bytes_sent=self.bytes_sent,
            bytes_recv=self.bytes_recv,
            acknowledged_saves=dict(self.acknowledged_saves),
            records=list(self.records),
            failure_reason=failure,
        )

    async def run_login_only(self, *, start_delay_s: float = 0.0) -> ClientResult:
        """Connect, LOGIN, and close (used for E2 start-burst measurements)."""
        if start_delay_s > 0.0:
            await asyncio.sleep(start_delay_s)
        ok = False
        failure = ""
        try:
            resp = await self.login()
            ok = bool(resp.get("ok"))
            if not ok:
                failure = str(resp.get("error_code", "LOGIN_FAILED"))
        except Exception as exc:
            failure = str(exc) or type(exc).__name__
        finally:
            await self.close()

        return ClientResult(
            student_id=self.student_id,
            group=self.config.group,
            completed=ok,
            submitted=False,
            handshakes=self.handshakes,
            reconnects=self.reconnects,
            bytes_sent=self.bytes_sent,
            bytes_recv=self.bytes_recv,
            records=list(self.records),
            failure_reason=failure,
        )

    async def run_request_burst(self, num_requests: int, *, start_delay_s: float = 0.0) -> ClientResult:
        """LOGIN then send num_requests SAVE frames in persistent or per-request mode (E4 / E8)."""
        if start_delay_s > 0.0:
            await asyncio.sleep(start_delay_s)
        ok = False
        failure = ""
        try:
            login_resp = await self.login()
            if not login_resp.get("ok"):
                return ClientResult(
                    student_id=self.student_id,
                    group=self.config.group,
                    completed=False,
                    submitted=False,
                    handshakes=self.handshakes,
                    reconnects=self.reconnects,
                    bytes_sent=self.bytes_sent,
                    bytes_recv=self.bytes_recv,
                    records=list(self.records),
                    failure_reason=str(login_resp.get("error_code", "LOGIN_FAILED")),
                )
            await self.get_paper()
            for i in range(num_requests):
                ans = generate_answer(
                    self.rng,
                    min_bytes=self.config.answer_min_bytes,
                    max_bytes=self.config.answer_max_bytes,
                )
                r = await self.save_answer(f"Q{(i % 10) + 1}", ans)
                if not r.get("ok"):
                    failure = str(r.get("error_code", "SAVE_FAILED"))
            sub = await self.submit()
            ok = bool(sub.get("ok"))
            if not ok and not failure:
                failure = str(sub.get("error_code", "SUBMIT_FAILED"))
        except Exception as exc:
            failure = str(exc) or type(exc).__name__
        finally:
            await self.close()

        return ClientResult(
            student_id=self.student_id,
            group=self.config.group,
            completed=ok,
            submitted=ok,
            handshakes=self.handshakes,
            reconnects=self.reconnects,
            bytes_sent=self.bytes_sent,
            bytes_recv=self.bytes_recv,
            acknowledged_saves=dict(self.acknowledged_saves),
            records=list(self.records),
            failure_reason=failure,
        )
