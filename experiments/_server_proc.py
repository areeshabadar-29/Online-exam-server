"""Shared helper for launching and cleanly stopping local Member A servers in experiments."""

from __future__ import annotations

import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_port_ready(port: int, host: str = "127.0.0.1", timeout_s: float = 8.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.05)
    raise TimeoutError(f"Server did not become ready on {host}:{port} within {timeout_s}s")


@contextmanager
def local_server(
    *,
    server_script: str = "server_async.py",
    extra_args: list[str] | None = None,
    metrics_csv: Path | None = None,
) -> Iterator[tuple[str, int, int]]:
    """Spawn a local exam server on an ephemeral loopback port and yield (host, port, pid)."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmpdir:
        db_path = Path(tmpdir) / "exam.db"
        port = free_port()
        cmd = [
            sys.executable,
            str(ROOT / server_script),
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--db",
            str(db_path),
        ]
        if metrics_csv is not None:
            cmd.extend(["--metrics-csv", str(metrics_csv)])
        if extra_args:
            cmd.extend(extra_args)

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            wait_port_ready(port)
            yield "127.0.0.1", port, proc.pid
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3.0)
