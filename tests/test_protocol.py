"""Tests for length-prefixed framing, partial reads/writes, and validation."""

from __future__ import annotations

import asyncio
import socket
import struct
import threading

import pytest

from protocol import (
    ERR_BAD_REQUEST,
    ERR_BAD_SEQ,
    FrameTooLargeError,
    ProtocolError,
    UnexpectedEOFError,
    async_read_frame,
    async_write_frame,
    encode_frame,
    read_frame,
    recv_exact,
    send_all,
    validate_request,
    write_frame,
)


def _tcp_pair() -> tuple[socket.socket, socket.socket]:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    cli.connect(srv.getsockname())
    acc, _ = srv.accept()
    srv.close()
    return cli, acc


def test_partial_reads_and_coalesced_writes() -> None:
    cli, acc = _tcp_pair()
    try:
        m1 = {"type": "LOGIN", "seq": 1, "student_id": "s1", "exam_id": "E1"}
        m2 = {"type": "SAVE", "seq": 2, "token": "t", "question_id": "Q1", "answer": "A"}
        raw = encode_frame(m1) + encode_frame(m2)

        def _drip_send() -> None:
            # Send 1 byte at a time to force partial recv() calls.
            for idx in range(len(raw)):
                send_all(cli, raw[idx : idx + 1])
            cli.shutdown(socket.SHUT_WR)

        t = threading.Thread(target=_drip_send)
        t.start()
        assert read_frame(acc) == m1
        assert read_frame(acc) == m2
        assert read_frame(acc) is None
        t.join(timeout=2.0)
    finally:
        cli.close()
        acc.close()


def test_unexpected_eof_mid_frame() -> None:
    cli, acc = _tcp_pair()
    try:
        frame = encode_frame({"type": "HEARTBEAT", "seq": 1, "token": "abc"})
        send_all(cli, frame[:6])  # Header + 2 bytes only
        cli.close()
        with pytest.raises(UnexpectedEOFError):
            read_frame(acc)
    finally:
        acc.close()


def test_oversized_frame_rejected() -> None:
    cli, acc = _tcp_pair()
    try:
        bad_header = struct.pack("!I", 128 * 1024)
        send_all(cli, bad_header)
        with pytest.raises(FrameTooLargeError):
            read_frame(acc, max_bytes=65536)
    finally:
        cli.close()
        acc.close()


def test_recv_exact_zero_and_clean_eof() -> None:
    cli, acc = _tcp_pair()
    try:
        assert recv_exact(acc, 0) == b""
        cli.close()
        assert recv_exact(acc, 4) == b""
    finally:
        acc.close()


def test_validate_request_errors() -> None:
    with pytest.raises(ProtocolError) as exc_type:
        validate_request({"type": "NOPE", "seq": 1})
    assert exc_type.value.code == ERR_BAD_REQUEST

    with pytest.raises(ProtocolError) as exc_seq:
        validate_request({"type": "LOGIN", "seq": -1, "student_id": "s1", "exam_id": "E1"})
    assert exc_seq.value.code == ERR_BAD_SEQ

    with pytest.raises(ProtocolError) as exc_bool:
        validate_request({"type": "LOGIN", "seq": True, "student_id": "s1", "exam_id": "E1"})
    assert exc_bool.value.code == ERR_BAD_SEQ

    with pytest.raises(ProtocolError) as exc_missing:
        validate_request({"type": "SAVE", "seq": 3, "token": "tok", "question_id": "Q1"})
    assert exc_missing.value.code == ERR_BAD_REQUEST


def test_async_framing_roundtrip() -> None:
    async def _run() -> None:
        received = []

        async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            while True:
                frame = await async_read_frame(reader)
                if frame is None:
                    break
                received.append(frame)
                await async_write_frame(writer, {"echo": frame["seq"]})
            writer.close()

        srv = await asyncio.start_server(_handler, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        await async_write_frame(writer, {"type": "HEARTBEAT", "seq": 7, "token": "t"})
        reply = await async_read_frame(reader)
        assert reply == {"echo": 7}
        writer.close()
        await writer.wait_closed()
        srv.close()
        await srv.wait_closed()
        assert len(received) == 1

    asyncio.run(_run())
