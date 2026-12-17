"""V3 Exam Server: asyncio event-loop TCP implementation with bounded in-flight requests."""

from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import socket

from limits import configure_client_socket
from protocol import (
    ERR_BAD_REQUEST,
    ERR_BUSY,
    ProtocolError,
    UnexpectedEOFError,
    async_read_frame,
    async_write_frame,
    make_error,
)
from server_common import (
    ConnectionContext,
    ExamServerCore,
    build_common_arg_parser,
    core_from_args,
)

logger = logging.getLogger("exam_server.v3")


class AsyncExamServer:
    """Event-driven asyncio TCP exam server (V3)."""

    def __init__(
        self,
        core: ExamServerCore,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        backlog: int = 1024,
        executor_workers: int | None = None,
    ) -> None:
        self.core = core
        self.host = host
        self.port = port
        self.backlog = backlog
        workers = executor_workers or min(64, max(8, core.limits_config.max_in_flight))
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix="v3-db"
        )
        self._server: asyncio.AbstractServer | None = None
        self._bound_port = 0
        self._loop: asyncio.AbstractEventLoop | None = None

    @property
    def server_port(self) -> int:
        return self._bound_port

    async def start(self) -> int:
        self._loop = asyncio.get_running_loop()
        self._server = await asyncio.start_server(
            self._handle_client,
            host=self.host,
            port=self.port,
            backlog=self.backlog,
            reuse_address=True,
        )
        sock = self._server.sockets[0]
        self._bound_port = sock.getsockname()[1]
        return self._bound_port

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        assert self._loop is not None
        peername = writer.get_extra_info("peername") or ("unknown", 0)
        peer_ip = str(peername[0])
        conn_id = self.core.next_conn_id()

        sock: socket.socket | None = writer.get_extra_info("socket")
        if sock is not None:
            configure_client_socket(sock, self.core.limits_config)

        def _force_close() -> None:
            if not writer.is_closing():
                self._loop.call_soon_threadsafe(writer.close)

        allowed, reason, retry_ms = self.core.limiter.try_accept(
            conn_id, peer_ip, close_cb=_force_close
        )
        if not allowed:
            self.core.metrics.on_rejected_busy()
            try:
                await asyncio.wait_for(
                    async_write_frame(
                        writer,
                        make_error(
                            ERR_BUSY,
                            reason or "Server busy",
                            retry_after_ms=retry_ms,
                        ),
                    ),
                    timeout=1.0,
                )
            except Exception:
                pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
            return

        self.core.metrics.on_accept()
        ctx = ConnectionContext(conn_id=conn_id, peer_ip=peer_ip)

        try:
            while True:
                timeout = (
                    self.core.limits_config.read_timeout_s
                    if ctx.authenticated
                    else self.core.limits_config.prelogin_timeout_s
                )
                try:
                    msg = await asyncio.wait_for(async_read_frame(reader), timeout=timeout)
                except ProtocolError as exc:
                    await async_write_frame(
                        writer, make_error(exc.code, exc.message, seq=exc.seq)
                    )
                    if exc.code == ERR_BAD_REQUEST:
                        break
                    continue
                except (
                    asyncio.TimeoutError,
                    UnexpectedEOFError,
                    ConnectionResetError,
                    BrokenPipeError,
                    OSError,
                ):
                    break

                if msg is None:
                    break

                resp = await self._loop.run_in_executor(
                    self._executor, self.core.handle_message, ctx, msg
                )
                try:
                    await async_write_frame(writer, resp)
                except (ConnectionResetError, BrokenPipeError, OSError):
                    break
        finally:
            self.core.limiter.release_connection(conn_id)
            self.core.metrics.on_disconnect()
            if not writer.is_closing():
                writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass

    async def stop(self, close_core: bool = True) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
        self._executor.shutdown(wait=False)
        if close_core:
            self.core.close()


async def _run_main() -> None:
    parser = build_common_arg_parser("V3 Asyncio Exam Server")
    args = parser.parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    core = core_from_args(args)
    server = AsyncExamServer(
        core, host=args.host, port=args.port, backlog=args.backlog
    )
    port = await server.start()
    logger.info("V3 AsyncExamServer listening on %s:%s", args.host, port)
    try:
        while True:
            await asyncio.sleep(1.0)
    except (KeyboardInterrupt, asyncio.CancelledError):
        logger.info("Shutting down V3 server")
    finally:
        await server.stop(close_core=True)


def main() -> None:
    try:
        asyncio.run(_run_main())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
