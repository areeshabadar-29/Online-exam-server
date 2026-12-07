"""V1 Exam Server: Thread-per-connection blocking TCP implementation."""

from __future__ import annotations

import logging
import socket
import threading

from limits import configure_client_socket, configure_listen_socket
from protocol import (
    ERR_BAD_REQUEST,
    ERR_BUSY,
    ProtocolError,
    UnexpectedEOFError,
    make_error,
    read_frame,
    write_frame,
)
from server_common import (
    ConnectionContext,
    ExamServerCore,
    build_common_arg_parser,
    core_from_args,
)

logger = logging.getLogger("exam_server.v1")


def serve_connection(
    core: ExamServerCore,
    conn: socket.socket,
    addr: tuple[str, int],
    conn_id: int,
) -> None:
    """Handle one client TCP connection in its own thread."""
    peer_ip = addr[0]
    ctx = ConnectionContext(conn_id=conn_id, peer_ip=peer_ip)
    configure_client_socket(conn, core.limits_config)

    try:
        while True:
            timeout = (
                core.limits_config.read_timeout_s
                if ctx.authenticated
                else core.limits_config.prelogin_timeout_s
            )
            conn.settimeout(timeout)
            try:
                msg = read_frame(conn)
            except ProtocolError as exc:
                write_frame(conn, make_error(exc.code, exc.message, seq=exc.seq))
                if exc.code == ERR_BAD_REQUEST:
                    break
                continue
            except (socket.timeout, TimeoutError):
                logger.debug("Connection %s (%s) timed out", conn_id, peer_ip)
                break
            except (UnexpectedEOFError, ConnectionResetError, BrokenPipeError, OSError):
                break

            if msg is None:
                break

            resp = core.handle_message(ctx, msg)
            try:
                write_frame(conn, resp)
            except (BrokenPipeError, ConnectionResetError, OSError):
                break
    finally:
        core.limiter.release_connection(conn_id)
        core.metrics.on_disconnect()
        try:
            conn.close()
        except OSError:
            pass


class ThreadedExamServer:
    """Thread-per-connection TCP exam server (V1)."""

    def __init__(
        self,
        core: ExamServerCore,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        backlog: int = 1024,
    ) -> None:
        self.core = core
        self.host = host
        self.port = port
        self.backlog = backlog
        self._stop_event = threading.Event()
        self._sock: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._active_threads: set[threading.Thread] = set()
        self._threads_lock = threading.Lock()
        self._bound_port = 0

    @property
    def server_port(self) -> int:
        return self._bound_port

    def start(self) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        configure_listen_socket(sock, self.core.limits_config)
        sock.bind((self.host, self.port))
        sock.listen(self.backlog)
        sock.settimeout(0.5)
        self._sock = sock
        self._bound_port = sock.getsockname()[1]
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="v1-accept", daemon=True
        )
        self._accept_thread.start()
        return self._bound_port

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
                self.core.metrics.on_rejected_busy()
                try:
                    conn.settimeout(1.0)
                    write_frame(
                        conn,
                        make_error(
                            ERR_BUSY,
                            reason or "Server busy",
                            retry_after_ms=retry_ms,
                        ),
                    )
                except OSError:
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass
                continue

            self.core.metrics.on_accept()
            t = threading.Thread(
                target=self._run_worker,
                args=(conn, addr, conn_id),
                name=f"v1-conn-{conn_id}",
                daemon=True,
            )
            with self._threads_lock:
                self._active_threads.add(t)
            t.start()

    def _run_worker(
        self, conn: socket.socket, addr: tuple[str, int], conn_id: int
    ) -> None:
        try:
            serve_connection(self.core, conn, addr, conn_id)
        finally:
            with self._threads_lock:
                self._active_threads.discard(threading.current_thread())

    def stop(self, close_core: bool = True) -> None:
        self._stop_event.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
        if close_core:
            self.core.close()


def main() -> None:
    parser = build_common_arg_parser("V1 Thread-per-connection Exam Server")
    args = parser.parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    core = core_from_args(args)
    server = ThreadedExamServer(
        core, host=args.host, port=args.port, backlog=args.backlog
    )
    port = server.start()
    logger.info("V1 ThreadedExamServer listening on %s:%s", args.host, port)
    try:
        while True:
            threading.Event().wait(1.0)
    except KeyboardInterrupt:
        logger.info("Shutting down V1 server")
    finally:
        server.stop(close_core=True)


if __name__ == "__main__":
    main()
