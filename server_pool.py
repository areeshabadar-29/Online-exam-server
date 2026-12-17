"""V2 Exam Server: Bounded thread-pool TCP implementation with bounded queue."""

from __future__ import annotations

import logging
import queue
import socket
import threading

from protocol import ERR_BUSY, make_error, write_frame
from limits import configure_listen_socket
from server_common import ExamServerCore, build_common_arg_parser, core_from_args
from server_threaded import serve_connection

logger = logging.getLogger("exam_server.v2")


class BoundedPoolExamServer:
    """Bounded worker-pool TCP exam server (V2)."""

    def __init__(
        self,
        core: ExamServerCore,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        backlog: int = 1024,
        pool_size: int = 64,
        queue_capacity: int = 256,
    ) -> None:
        self.core = core
        self.host = host
        self.port = port
        self.backlog = backlog
        self.pool_size = max(1, pool_size)
        self.queue_capacity = max(1, queue_capacity)
        self._conn_queue: queue.Queue[
            tuple[socket.socket, tuple[str, int], int] | None
        ] = queue.Queue(maxsize=self.queue_capacity)
        self._stop_event = threading.Event()
        self._sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._workers: list[threading.Thread] = []
        self._bound_port = 0

    @property
    def server_port(self) -> int:
        return self._bound_port

    def start(self) -> int:
        for i in range(self.pool_size):
            t = threading.Thread(
                target=self._worker_loop,
                name=f"v2-pool-{i}",
                daemon=True,
            )
            self._workers.append(t)
            t.start()

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        configure_listen_socket(sock, self.core.limits_config)
        sock.bind((self.host, self.port))
        sock.listen(self.backlog)
        sock.settimeout(0.5)
        self._sock = sock
        self._bound_port = sock.getsockname()[1]

        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="v2-accept", daemon=True
        )
        self._accept_thread.start()
        return self._bound_port

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            item = self._conn_queue.get()
            self.core.metrics.set_queue_length(self._conn_queue.qsize())
            if item is None:
                break
            conn, addr, conn_id = item
            serve_connection(self.core, conn, addr, conn_id)

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop_event.is_set():
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break

            conn_id = self.core.next_conn_id()

            def _force_close(c: socket.socket = conn) -> None:
                try:
                    c.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    c.close()
                except OSError:
                    pass

            allowed, reason, retry_ms = self.core.limiter.try_accept(
                conn_id, addr[0], close_cb=_force_close
            )
            if not allowed:
                self._reject_busy(conn, reason or "Server busy", retry_ms)
                continue

            try:
                self._conn_queue.put_nowait((conn, addr, conn_id))
                self.core.metrics.set_queue_length(self._conn_queue.qsize())
                self.core.metrics.on_accept()
            except queue.Full:
                self.core.limiter.release_connection(conn_id)
                self._reject_busy(
                    conn,
                    "Worker pool queue full",
                    self.core.limiter.jittered_retry_ms(),
                )

    def _reject_busy(
        self, conn: socket.socket, reason: str, retry_ms: int | None
    ) -> None:
        self.core.metrics.on_rejected_busy()
        try:
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            conn.settimeout(0.25)
            write_frame(
                conn, make_error(ERR_BUSY, reason, retry_after_ms=retry_ms)
            )
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def stop(self, close_core: bool = True) -> None:
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
        for _ in self._workers:
            try:
                self._conn_queue.put_nowait(None)
            except queue.Full:
                pass
        if close_core:
            self.core.close()


def main() -> None:
    parser = build_common_arg_parser("V2 Bounded Thread-Pool Exam Server")
    parser.add_argument(
        "--pool-size", type=int, default=64, help="Number of worker threads"
    )
    parser.add_argument(
        "--queue-capacity", type=int, default=256, help="Bounded accept queue size"
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    core = core_from_args(args)
    server = BoundedPoolExamServer(
        core,
        host=args.host,
        port=args.port,
        backlog=args.backlog,
        pool_size=args.pool_size,
        queue_capacity=args.queue_capacity,
    )
    port = server.start()
    logger.info(
        "V2 BoundedPoolExamServer listening on %s:%s (pool=%s, queue=%s)",
        args.host,
        port,
        args.pool_size,
        args.queue_capacity,
    )
    try:
        while True:
            threading.Event().wait(1.0)
    except KeyboardInterrupt:
        logger.info("Shutting down V2 server")
    finally:
        server.stop(close_core=True)


if __name__ == "__main__":
    main()
