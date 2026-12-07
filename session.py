"""Session lifecycle, authoritative timer, resume, and idempotent SAVE/SUBMIT logic."""

from __future__ import annotations

import json
import secrets
import sqlite3
import time
from typing import Any

from protocol import (
    ERR_ALREADY_SUBMITTED,
    ERR_BAD_REQUEST,
    ERR_EXPIRED,
    ERR_UNAUTHORIZED,
    MSG_GET_PAPER,
    MSG_HEARTBEAT,
    MSG_LOGIN,
    MSG_PAPER,
    MSG_RESUME,
    MSG_SAVE,
    MSG_SUBMIT,
    make_ack,
    make_error,
)
from store import DEFAULT_PAPER_QUESTIONS, ExamStore


class SessionManager:
    """Coordinates exam sessions, idempotency, and durable persistence."""

    def __init__(
        self,
        store: ExamStore,
        *,
        default_exam_id: str = "CSC340-MIDTERM",
        default_duration_s: float = 300.0,
        submit_grace_s: float = 0.0,
    ) -> None:
        self.store = store
        self.default_exam_id = default_exam_id
        self.default_duration_s = float(default_duration_s)
        self.submit_grace_s = float(submit_grace_s)
        self.store.ensure_exam(default_exam_id, duration_s=self.default_duration_s)

    @staticmethod
    def compute_remaining(expires_at: float, now: float | None = None) -> float:
        cur = time.time() if now is None else now
        return max(0.0, expires_at - cur)

    @staticmethod
    def effective_status(session: dict[str, Any], now: float | None = None) -> str:
        if session["status"] == "SUBMITTED":
            return "SUBMITTED"
        cur = time.time() if now is None else now
        if cur >= float(session["expires_at"]):
            return "EXPIRED"
        return "ACTIVE"

    def login(
        self,
        student_id: str,
        exam_id: str,
        seq: int,
        *,
        client_group: str | None = None,
    ) -> tuple[dict[str, Any], str]:
        """Create or retrieve an existing session for (student_id, exam_id).

        Returns (response_payload, token).
        """
        now = time.time()

        def _op(conn: sqlite3.Connection) -> tuple[str, float, str, bool]:
            exam_row = conn.execute(
                "SELECT duration_s FROM exams WHERE exam_id = ?", (exam_id,)
            ).fetchone()
            if exam_row is None:
                duration_s = self.default_duration_s
                conn.execute(
                    """
                    INSERT INTO exams (exam_id, title, duration_s, paper_json)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(exam_id) DO NOTHING
                    """,
                    (
                        exam_id,
                        f"Exam {exam_id}",
                        duration_s,
                        json.dumps(DEFAULT_PAPER_QUESTIONS),
                    ),
                )
            else:
                duration_s = float(exam_row["duration_s"])

            existing = conn.execute(
                "SELECT * FROM sessions WHERE student_id = ? AND exam_id = ?",
                (student_id, exam_id),
            ).fetchone()
            if existing is not None:
                token = existing["token"]
                expires_at = float(existing["expires_at"])
                status = self.effective_status(dict(existing), now=now)
                conn.execute(
                    "UPDATE sessions SET last_seen_at = ?, status = ? WHERE token = ?",
                    (now, status, token),
                )
                return token, expires_at, status, True

            token = secrets.token_urlsafe(24)
            expires_at = now + duration_s
            conn.execute(
                """
                INSERT INTO sessions (
                    token, student_id, exam_id, client_group,
                    created_at, expires_at, status, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'ACTIVE', ?)
                """,
                (token, student_id, exam_id, client_group, now, expires_at, now),
            )
            return token, expires_at, "ACTIVE", False

        token, expires_at, status, existed = self.store.run_write(_op)
        remaining_s = self.compute_remaining(expires_at, now=now)
        resp = make_ack(
            MSG_LOGIN,
            seq,
            remaining_s,
            status=status,
            duplicate=existed,
            token=token,
            extra={"exam_id": exam_id, "student_id": student_id},
        )
        return resp, token

    def get_paper(self, token: str, seq: int) -> dict[str, Any]:
        session = self.store.get_session(token)
        if session is None:
            return make_error(ERR_UNAUTHORIZED, "Invalid session token", seq=seq)
        now = time.time()
        remaining_s = self.compute_remaining(float(session["expires_at"]), now=now)
        status = self.effective_status(session, now=now)
        if status == "EXPIRED":
            return make_error(
                ERR_EXPIRED,
                "Exam time has expired",
                seq=seq,
                remaining_s=0.0,
            )
        exam = self.store.get_exam(session["exam_id"])
        questions = exam["questions"] if exam else DEFAULT_PAPER_QUESTIONS
        return {
            "type": MSG_PAPER,
            "ok": True,
            "request_type": MSG_GET_PAPER,
            "seq": seq,
            "exam_id": session["exam_id"],
            "status": status,
            "questions": questions,
            "remaining_s": round(remaining_s, 3),
            "server_ts": round(now, 3),
        }

    def save_answer(
        self,
        token: str,
        question_id: str,
        client_seq: int,
        answer: Any,
    ) -> dict[str, Any]:
        """Durably save an answer, enforcing idempotency on (token, question_id, client_seq)."""
        now = time.time()

        # Fast-path idempotency check before enqueueing a write.
        stored_ack = self.store.get_saved_answer_ack(token, question_id, client_seq)
        if stored_ack is not None:
            session = self.store.get_session(token)
            remaining_s = (
                self.compute_remaining(float(session["expires_at"]), now=now)
                if session
                else 0.0
            )
            replay = dict(stored_ack)
            replay["duplicate"] = True
            replay["remaining_s"] = round(remaining_s, 3)
            replay["server_ts"] = round(now, 3)
            return replay

        answer_json = json.dumps(answer, separators=(",", ":"), ensure_ascii=False)

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM sessions WHERE token = ?", (token,)
            ).fetchone()
            if row is None:
                return make_error(ERR_UNAUTHORIZED, "Invalid session token", seq=client_seq)

            # Re-check inside write transaction in case of concurrent duplicate request.
            dup = conn.execute(
                """
                SELECT ack_json FROM answers
                WHERE token = ? AND question_id = ? AND client_seq = ?
                """,
                (token, question_id, client_seq),
            ).fetchone()
            if dup is not None:
                replay = json.loads(dup["ack_json"])
                replay["duplicate"] = True
                replay["remaining_s"] = round(
                    self.compute_remaining(float(row["expires_at"]), now=now), 3
                )
                replay["server_ts"] = round(now, 3)
                return replay

            session = dict(row)
            status = self.effective_status(session, now=now)
            remaining_s = self.compute_remaining(float(session["expires_at"]), now=now)

            if status == "SUBMITTED":
                return make_error(
                    ERR_ALREADY_SUBMITTED,
                    "Exam already submitted",
                    seq=client_seq,
                    remaining_s=remaining_s,
                )
            if status == "EXPIRED":
                conn.execute(
                    "UPDATE sessions SET status = 'EXPIRED', last_seen_at = ? WHERE token = ?",
                    (now, token),
                )
                return make_error(
                    ERR_EXPIRED,
                    "Exam time has expired",
                    seq=client_seq,
                    remaining_s=0.0,
                )

            ack = make_ack(
                MSG_SAVE,
                client_seq,
                remaining_s,
                status="ACTIVE",
                duplicate=False,
                extra={"question_id": question_id},
            )
            ack_json = json.dumps(ack, separators=(",", ":"), ensure_ascii=False)

            conn.execute(
                """
                INSERT INTO answers (token, question_id, client_seq, answer_json, saved_at, ack_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (token, question_id, client_seq, answer_json, now, ack_json),
            )
            conn.execute(
                """
                INSERT INTO latest_answers (token, question_id, client_seq, answer_json, saved_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(token, question_id) DO UPDATE SET
                    client_seq = CASE
                        WHEN excluded.client_seq >= latest_answers.client_seq
                        THEN excluded.client_seq
                        ELSE latest_answers.client_seq
                    END,
                    answer_json = CASE
                        WHEN excluded.client_seq >= latest_answers.client_seq
                        THEN excluded.answer_json
                        ELSE latest_answers.answer_json
                    END,
                    saved_at = CASE
                        WHEN excluded.client_seq >= latest_answers.client_seq
                        THEN excluded.saved_at
                        ELSE latest_answers.saved_at
                    END
                """,
                (token, question_id, client_seq, answer_json, now),
            )
            conn.execute(
                "UPDATE sessions SET last_seen_at = ? WHERE token = ?",
                (now, token),
            )
            return ack

        return self.store.run_write(_op)

    def submit(self, token: str, seq: int) -> dict[str, Any]:
        """Perform a one-way idempotent exam submission."""
        now = time.time()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            row = conn.execute(
                "SELECT * FROM sessions WHERE token = ?", (token,)
            ).fetchone()
            if row is None:
                return make_error(ERR_UNAUTHORIZED, "Invalid session token", seq=seq)

            session = dict(row)
            remaining_s = self.compute_remaining(float(session["expires_at"]), now=now)

            if session["status"] == "SUBMITTED" and session["submit_ack_json"]:
                orig = json.loads(session["submit_ack_json"])
                orig["duplicate"] = True
                orig["seq"] = seq
                orig["remaining_s"] = round(remaining_s, 3)
                orig["server_ts"] = round(now, 3)
                return orig

            if now > float(session["expires_at"]) + self.submit_grace_s:
                conn.execute(
                    "UPDATE sessions SET status = 'EXPIRED', last_seen_at = ? WHERE token = ?",
                    (now, token),
                )
                return make_error(
                    ERR_EXPIRED,
                    "Exam time has expired before submission",
                    seq=seq,
                    remaining_s=0.0,
                )

            saved_count_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM latest_answers WHERE token = ?",
                (token,),
            ).fetchone()
            saved_count = int(saved_count_row["cnt"]) if saved_count_row else 0

            ack = make_ack(
                MSG_SUBMIT,
                seq,
                remaining_s,
                status="SUBMITTED",
                duplicate=False,
                extra={"saved_count": saved_count},
            )
            ack_json = json.dumps(ack, separators=(",", ":"), ensure_ascii=False)
            conn.execute(
                """
                UPDATE sessions
                SET status = 'SUBMITTED',
                    submitted_at = ?,
                    last_seen_at = ?,
                    submit_ack_json = ?
                WHERE token = ?
                """,
                (now, now, ack_json, token),
            )
            return ack

        return self.store.run_write(_op)

    def heartbeat(self, token: str, seq: int) -> dict[str, Any]:
        session = self.store.get_session(token)
        if session is None:
            return make_error(ERR_UNAUTHORIZED, "Invalid session token", seq=seq)
        now = time.time()
        status = self.effective_status(session, now=now)
        remaining_s = self.compute_remaining(float(session["expires_at"]), now=now)
        if status == "EXPIRED":
            return make_error(
                ERR_EXPIRED,
                "Exam time has expired",
                seq=seq,
                remaining_s=0.0,
            )
        return make_ack(
            MSG_HEARTBEAT,
            seq,
            remaining_s,
            status=status,
            duplicate=False,
        )

    def resume(self, token: str, seq: int) -> dict[str, Any]:
        session = self.store.get_session(token)
        if session is None:
            return make_error(ERR_UNAUTHORIZED, "Invalid session token", seq=seq)
        now = time.time()
        status = self.effective_status(session, now=now)
        remaining_s = self.compute_remaining(float(session["expires_at"]), now=now)
        latest = self.store.get_latest_answers(token)
        saved_questions = {
            qid: {"seq": info["seq"], "saved_at": info["saved_at"]}
            for qid, info in latest.items()
        }
        return make_ack(
            MSG_RESUME,
            seq,
            remaining_s,
            status=status,
            duplicate=False,
            token=token,
            saved_questions=saved_questions,
            extra={
                "exam_id": session["exam_id"],
                "student_id": session["student_id"],
                "saved_count": len(saved_questions),
            },
        )
