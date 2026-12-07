"""Length-prefixed JSON framing and message definitions for the exam protocol."""

from __future__ import annotations

import asyncio
import json
import socket
import struct
import time
from typing import Any

HEADER_FORMAT = "!I"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)
DEFAULT_MAX_FRAME_BYTES = 65536

# Client -> Server message types
MSG_LOGIN = "LOGIN"
MSG_GET_PAPER = "GET_PAPER"
MSG_SAVE = "SAVE"
MSG_HEARTBEAT = "HEARTBEAT"
MSG_SUBMIT = "SUBMIT"
MSG_RESUME = "RESUME"

VALID_REQUEST_TYPES = frozenset(
    {
        MSG_LOGIN,
        MSG_GET_PAPER,
        MSG_SAVE,
        MSG_HEARTBEAT,
        MSG_SUBMIT,
        MSG_RESUME,
    }
)

# Server -> Client message types
MSG_ACK = "ACK"
MSG_PAPER = "PAPER"
MSG_ERROR = "ERROR"

# Error codes
ERR_BUSY = "BUSY"
ERR_EXPIRED = "EXPIRED"
ERR_BAD_SEQ = "BAD_SEQ"
ERR_BAD_REQUEST = "BAD_REQUEST"
ERR_UNAUTHORIZED = "UNAUTHORIZED"
ERR_ALREADY_SUBMITTED = "ALREADY_SUBMITTED"
ERR_RATE_LIMITED = "RATE_LIMITED"
ERR_INTERNAL = "INTERNAL_ERROR"


class ProtocolError(Exception):
    """Raised when a frame or message violates the wire protocol."""

    def __init__(self, code: str, message: str, seq: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.seq = seq


class FrameTooLargeError(ProtocolError):
    """Raised when an incoming or outgoing frame exceeds max_bytes."""

    def __init__(self, length: int, max_bytes: int) -> None:
        super().__init__(
            ERR_BAD_REQUEST,
            f"Frame length {length} exceeds maximum allowed {max_bytes} bytes",
        )
        self.length = length
        self.max_bytes = max_bytes


class UnexpectedEOFError(EOFError):
    """Raised when a TCP peer closes the connection mid-frame."""


def encode_frame(payload: dict[str, Any], max_bytes: int = DEFAULT_MAX_FRAME_BYTES) -> bytes:
    """Serialize a dictionary as a 4-byte length-prefixed UTF-8 JSON frame."""
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(body) > max_bytes:
        raise FrameTooLargeError(len(body), max_bytes)
    return struct.pack(HEADER_FORMAT, len(body)) + body


def decode_body(body: bytes) -> dict[str, Any]:
    """Parse a JSON object body into a dictionary, raising ProtocolError on invalid input."""
    try:
        obj = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProtocolError(ERR_BAD_REQUEST, f"Invalid JSON payload: {exc}") from exc
    if not isinstance(obj, dict):
        raise ProtocolError(ERR_BAD_REQUEST, "Payload must be a JSON object")
    return obj


def recv_exact(sock: socket.socket, n: int) -> bytes:
    """Read exactly n bytes from a blocking socket, handling partial reads.

    Returns b"" only if EOF occurs immediately at byte 0.
    Raises UnexpectedEOFError if EOF occurs after reading 1..n-1 bytes.
    """
    if n == 0:
        return b""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            if not chunks:
                return b""
            raise UnexpectedEOFError(
                f"Connection closed after {n - remaining} of {n} expected bytes"
            )
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_all(sock: socket.socket, data: bytes) -> None:
    """Write all bytes to a blocking socket, handling partial sends."""
    view = memoryview(data)
    sent = 0
    total = len(data)
    while sent < total:
        n = sock.send(view[sent:])
        if n == 0:
            raise BrokenPipeError("Socket send returned 0 bytes")
        sent += n


def read_frame(
    sock: socket.socket, max_bytes: int = DEFAULT_MAX_FRAME_BYTES
) -> dict[str, Any] | None:
    """Read and decode one length-prefixed JSON frame from a blocking socket.

    Returns None on clean EOF at a frame boundary.
    """
    header = recv_exact(sock, HEADER_SIZE)
    if not header:
        return None
    (length,) = struct.unpack(HEADER_FORMAT, header)
    if length == 0:
        raise ProtocolError(ERR_BAD_REQUEST, "Empty frame is not valid")
    if length > max_bytes:
        raise FrameTooLargeError(length, max_bytes)
    body = recv_exact(sock, length)
    if len(body) < length:
        raise UnexpectedEOFError("Connection closed before frame body completed")
    return decode_body(body)


def write_frame(
    sock: socket.socket,
    payload: dict[str, Any],
    max_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> None:
    """Encode and send a single length-prefixed JSON frame on a blocking socket."""
    send_all(sock, encode_frame(payload, max_bytes=max_bytes))


async def async_read_frame(
    reader: asyncio.StreamReader,
    max_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> dict[str, Any] | None:
    """Read and decode one length-prefixed JSON frame from an asyncio StreamReader.

    Returns None on clean EOF at a frame boundary.
    """
    try:
        header = await reader.readexactly(HEADER_SIZE)
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            return None
        raise UnexpectedEOFError(
            f"Connection closed after {len(exc.partial)} of {HEADER_SIZE} header bytes"
        ) from exc

    (length,) = struct.unpack(HEADER_FORMAT, header)
    if length == 0:
        raise ProtocolError(ERR_BAD_REQUEST, "Empty frame is not valid")
    if length > max_bytes:
        raise FrameTooLargeError(length, max_bytes)

    try:
        body = await reader.readexactly(length)
    except asyncio.IncompleteReadError as exc:
        raise UnexpectedEOFError(
            f"Connection closed after {len(exc.partial)} of {length} body bytes"
        ) from exc
    return decode_body(body)


async def async_write_frame(
    writer: asyncio.StreamWriter,
    payload: dict[str, Any],
    max_bytes: int = DEFAULT_MAX_FRAME_BYTES,
) -> None:
    """Encode, write, and drain one length-prefixed JSON frame on an asyncio StreamWriter."""
    writer.write(encode_frame(payload, max_bytes=max_bytes))
    await writer.drain()


def validate_request(msg: dict[str, Any]) -> tuple[str, int]:
    """Validate common envelope fields (`type` and `seq`) and return them."""
    msg_type = msg.get("type")
    if not isinstance(msg_type, str) or msg_type not in VALID_REQUEST_TYPES:
        seq_val = msg.get("seq")
        seq = seq_val if isinstance(seq_val, int) and not isinstance(seq_val, bool) else 0
        raise ProtocolError(ERR_BAD_REQUEST, f"Unsupported message type: {msg_type!r}", seq=seq)

    seq = msg.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
        raise ProtocolError(ERR_BAD_SEQ, "Field 'seq' must be a non-negative integer", seq=0)

    required_by_type = {
        MSG_LOGIN: ("student_id", "exam_id"),
        MSG_GET_PAPER: ("token",),
        MSG_SAVE: ("token", "question_id", "answer"),
        MSG_HEARTBEAT: ("token",),
        MSG_SUBMIT: ("token",),
        MSG_RESUME: ("token",),
    }
    for field in required_by_type[msg_type]:
        val = msg.get(field)
        if val is None or (isinstance(val, str) and not val.strip()):
            raise ProtocolError(
                ERR_BAD_REQUEST, f"Missing or empty required field '{field}'", seq=seq
            )

    return msg_type, seq


def make_ack(
    request_type: str,
    seq: int,
    remaining_s: float,
    *,
    status: str = "ACTIVE",
    duplicate: bool = False,
    token: str | None = None,
    saved_questions: dict[str, Any] | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a standard ACK response carrying seq and authoritative remaining time."""
    resp: dict[str, Any] = {
        "type": MSG_ACK,
        "ok": True,
        "request_type": request_type,
        "seq": seq,
        "status": status,
        "duplicate": duplicate,
        "remaining_s": round(max(0.0, remaining_s), 3),
        "server_ts": round(time.time(), 3),
    }
    if token is not None:
        resp["token"] = token
    if saved_questions is not None:
        resp["saved_questions"] = saved_questions
    if extra:
        resp.update(extra)
    return resp


def make_error(
    error_code: str,
    message: str,
    *,
    seq: int = 0,
    remaining_s: float = 0.0,
    retry_after_ms: int | None = None,
) -> dict[str, Any]:
    """Construct a standard ERROR response."""
    resp: dict[str, Any] = {
        "type": MSG_ERROR,
        "ok": False,
        "error_code": error_code,
        "message": message,
        "seq": seq,
        "remaining_s": round(max(0.0, remaining_s), 3),
        "server_ts": round(time.time(), 3),
    }
    if retry_after_ms is not None:
        resp["retry_after_ms"] = retry_after_ms
    return resp
