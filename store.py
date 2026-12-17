"""SQLite WAL durable storage with per-save and group-commit flush policies."""

from __future__ import annotations

import concurrent.futures
import json
import queue
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal

FlushPolicy = Literal["per_save", "group_commit"]


class WriteQueueFullError(RuntimeError):
    """Raised when the bounded durable write queue rejects an overload write."""

DEFAULT_PAPER_QUESTIONS = [
    {
        "question_id": f"Q{i}",
        "prompt": f"Computer Networks Question {i}: Choose the best transport option.",
        "options": ["A", "B", "C", "D"],
    }
    for i in range(1, 11)
]


@dataclass
class _WriteOp:
    fn: Callable[[sqlite3.Connection], Any]
    future: concurrent.futures.Future[Any]


class ExamStore:
    """Crash-safe SQLite WAL store with a dedicated writer thread.

    All mutating operations execute through the writer thread so concurrent
    client handlers (threaded or asyncio) never hit SQLITE_BUSY write locks,
    and ACKs are only released after the SQLite COMMIT (fsync) succeeds.
    """

    def __init__(
        self,
        db_path: str | Path,
        *,
        flush_policy: FlushPolicy = "per_save",
        group_commit_ms: float = 5.0,
        group_commit_max_batch: int = 512,
        synchronous: str = "FULL",
        max_write_queue: int = 0,
    ) -> None:
        if flush_policy not in ("per_save", "group_commit"):
            raise ValueError(f"Invalid flush_policy: {flush_policy!r}")
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.flush_policy: FlushPolicy = flush_policy
        self.group_commit_s = max(0.001, group_commit_ms / 1000.0)
        self.group_commit_max_batch = max(1, group_commit_max_batch)
        self.synchronous = synchronous
        self.max_write_queue = max(0, max_write_queue)

        self._write_queue: queue.Queue[_WriteOp | None] = queue.Queue()
        self._commits_total = 0
        self._ops_committed = 0
        self._stats_lock = threading.Lock()
        self._closed = False

        self._writer_ready = threading.Event()
        self._writer_init_error: BaseException | None = None
        self._writer_thread = threading.Thread(
            target=self._writer_loop,
            name="exam-store-writer",
            daemon=True,
        )
        self._writer_thread.start()
        self._writer_ready.wait()
        if self._writer_init_error is not None:
            raise self._writer_init_error

        # Read pool using thread-local connections in WAL mode.
        self._local = threading.local()
        self._read_conns: list[sqlite3.Connection] = []
        self._read_lock = threading.Lock()

    def _configure_connection(self, conn: sqlite3.Connection) -> None:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute(f"PRAGMA synchronous={self.synchronous};")
        conn.execute("PRAGMA wal_autocheckpoint=4000;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")

    def _init_schema(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS exams (
                exam_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                duration_s REAL NOT NULL,
                paper_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token TEXT PRIMARY KEY,
                student_id TEXT NOT NULL,
                exam_id TEXT NOT NULL,
                client_group TEXT,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                status TEXT NOT NULL,
                submitted_at REAL,
                last_seen_at REAL NOT NULL,
                submit_ack_json TEXT,
                UNIQUE(student_id, exam_id)
            );

            CREATE INDEX IF NOT EXISTS idx_sessions_student_exam
                ON sessions(student_id, exam_id);

            CREATE TABLE IF NOT EXISTS answers (
                token TEXT NOT NULL,
                question_id TEXT NOT NULL,
                client_seq INTEGER NOT NULL,
                answer_json TEXT NOT NULL,
                saved_at REAL NOT NULL,
                ack_json TEXT NOT NULL,
                PRIMARY KEY (token, question_id, client_seq),
                FOREIGN KEY (token) REFERENCES sessions(token)
            );

            CREATE INDEX IF NOT EXISTS idx_answers_token
                ON answers(token);

            CREATE TABLE IF NOT EXISTS latest_answers (
                token TEXT NOT NULL,
                question_id TEXT NOT NULL,
                client_seq INTEGER NOT NULL,
                answer_json TEXT NOT NULL,
                saved_at REAL NOT NULL,
                PRIMARY KEY (token, question_id),
                FOREIGN KEY (token) REFERENCES sessions(token)
            );
            """
        )
        conn.commit()

    def _get_read_conn(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            self._configure_connection(conn)
            self._local.conn = conn
            with self._read_lock:
                self._read_conns.append(conn)
        return conn

    def _writer_loop(self) -> None:
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None)
            self._configure_connection(conn)
            self._init_schema(conn)
        except BaseException as exc:
            self._writer_init_error = exc
            self._writer_ready.set()
            return

        self._writer_ready.set()

        try:
            while True:
                first = self._write_queue.get()
                if first is None:
                    break

                batch = [first]
                if self.flush_policy == "group_commit":
                    deadline = time.monotonic() + self.group_commit_s
                    while len(batch) < self.group_commit_max_batch:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        try:
                            nxt = self._write_queue.get(timeout=remaining)
                        except queue.Empty:
                            break
                        if nxt is None:
                            # Re-queue shutdown sentinel after finishing current batch.
                            self._write_queue.put(None)
                            break
                        batch.append(nxt)

                self._execute_batch(conn, batch)
        finally:
            conn.close()

    def _execute_batch(self, conn: sqlite3.Connection, batch: list[_WriteOp]) -> None:
        results: list[tuple[_WriteOp, Any, BaseException | None]] = []
        try:
            conn.execute("BEGIN IMMEDIATE;")
            for idx, op in enumerate(batch):
                sp = f"sp_{idx}"
                conn.execute(f"SAVEPOINT {sp};")
                try:
                    res = op.fn(conn)
                    conn.execute(f"RELEASE SAVEPOINT {sp};")
                    results.append((op, res, None))
                except BaseException as exc:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp};")
                    conn.execute(f"RELEASE SAVEPOINT {sp};")
                    results.append((op, None, exc))
            conn.execute("COMMIT;")
            with self._stats_lock:
                self._commits_total += 1
                self._ops_committed += sum(1 for _, _, err in results if err is None)
        except BaseException as commit_exc:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            for op in batch:
                if not op.future.done():
                    op.future.set_exception(commit_exc)
            return

        for op, res, err in results:
            if err is not None:
                op.future.set_exception(err)
            else:
                op.future.set_result(res)

    def run_write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        """Submit a write callback to the durable writer thread and block until committed."""
        if self._closed:
            raise RuntimeError("ExamStore is closed")
        if self.max_write_queue > 0 and self._write_queue.qsize() >= self.max_write_queue:
            raise WriteQueueFullError(
                f"Durable write queue depth exceeded ({self.max_write_queue})"
            )
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._write_queue.put(_WriteOp(fn=fn, future=fut))
        return fut.result()

    def run_write_future(
        self, fn: Callable[[sqlite3.Connection], Any]
    ) -> concurrent.futures.Future[Any]:
        """Submit a write callback and return its Future (useful for asyncio wrapping)."""
        if self._closed:
            raise RuntimeError("ExamStore is closed")
        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._write_queue.put(_WriteOp(fn=fn, future=fut))
        return fut

    def ensure_exam(
        self,
        exam_id: str,
        *,
        title: str = "CSC340 Mid-Term Exam",
        duration_s: float = 300.0,
        questions: list[dict[str, Any]] | None = None,
    ) -> None:
        """Ensure an exam definition exists in the database."""
        paper_json = json.dumps(questions or DEFAULT_PAPER_QUESTIONS)

        def _op(conn: sqlite3.Connection) -> None:
            conn.execute(
                """
                INSERT INTO exams (exam_id, title, duration_s, paper_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(exam_id) DO NOTHING
                """,
                (exam_id, title, duration_s, paper_json),
            )

        self.run_write(_op)

    def get_exam(self, exam_id: str) -> dict[str, Any] | None:
        conn = self._get_read_conn()
        row = conn.execute(
            "SELECT exam_id, title, duration_s, paper_json FROM exams WHERE exam_id = ?",
            (exam_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "exam_id": row["exam_id"],
            "title": row["title"],
            "duration_s": float(row["duration_s"]),
            "questions": json.loads(row["paper_json"]),
        }

    def get_session(self, token: str) -> dict[str, Any] | None:
        conn = self._get_read_conn()
        row = conn.execute(
            "SELECT * FROM sessions WHERE token = ?",
            (token,),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_session_by_student(self, student_id: str, exam_id: str) -> dict[str, Any] | None:
        conn = self._get_read_conn()
        row = conn.execute(
            "SELECT * FROM sessions WHERE student_id = ? AND exam_id = ?",
            (student_id, exam_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def get_saved_answer_ack(
        self, token: str, question_id: str, client_seq: int
    ) -> dict[str, Any] | None:
        conn = self._get_read_conn()
        row = conn.execute(
            """
            SELECT ack_json FROM answers
            WHERE token = ? AND question_id = ? AND client_seq = ?
            """,
            (token, question_id, client_seq),
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["ack_json"])

    def get_latest_answers(self, token: str) -> dict[str, dict[str, Any]]:
        conn = self._get_read_conn()
        rows = conn.execute(
            """
            SELECT question_id, client_seq, answer_json, saved_at
            FROM latest_answers
            WHERE token = ?
            ORDER BY question_id
            """,
            (token,),
        ).fetchall()
        return {
            row["question_id"]: {
                "seq": int(row["client_seq"]),
                "answer": json.loads(row["answer_json"]),
                "saved_at": float(row["saved_at"]),
            }
            for row in rows
        }

    def stats(self) -> dict[str, int]:
        with self._stats_lock:
            return {
                "commits_total": self._commits_total,
                "ops_committed": self._ops_committed,
            }

    def journal_mode(self) -> str:
        conn = self._get_read_conn()
        row = conn.execute("PRAGMA journal_mode;").fetchone()
        return str(row[0]).lower() if row else ""

    def count_all_saved_answers(self) -> int:
        conn = self._get_read_conn()
        row = conn.execute("SELECT COUNT(*) AS cnt FROM answers").fetchone()
        return int(row["cnt"]) if row else 0

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._write_queue.put(None)
        self._writer_thread.join(timeout=5.0)
        with self._read_lock:
            for conn in self._read_conns:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._read_conns.clear()
