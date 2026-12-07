"""Tests for SQLite WAL durability, group commit, idempotency, resume, and timer expiry."""

from __future__ import annotations

import concurrent.futures
import time
from pathlib import Path

from protocol import ERR_ALREADY_SUBMITTED, ERR_EXPIRED
from session import SessionManager
from store import ExamStore


def test_wal_mode_and_per_save_durability(tmp_path: Path) -> None:
    db_path = tmp_path / "exam.db"
    store = ExamStore(db_path, flush_policy="per_save")
    assert store.journal_mode() == "wal"

    mgr = SessionManager(store, default_duration_s=120.0)
    login_resp, token = mgr.login("stu-1", "CSC340-MIDTERM", seq=1)
    assert login_resp["ok"] is True
    assert login_resp["remaining_s"] > 100.0

    save_resp = mgr.save_answer(token, "Q1", client_seq=2, answer="Option B")
    assert save_resp["ok"] is True
    assert save_resp["duplicate"] is False

    # Idempotent repeat with same (token, question_id, seq) writes nothing new.
    dup_resp = mgr.save_answer(token, "Q1", client_seq=2, answer="Option B")
    assert dup_resp["ok"] is True
    assert dup_resp["duplicate"] is True
    assert store.count_all_saved_answers() == 1
    store.close()

    # Reopen store and verify state survived.
    reopened = ExamStore(db_path, flush_policy="per_save")
    reopened_mgr = SessionManager(reopened, default_duration_s=120.0)
    resume_resp = reopened_mgr.resume(token, seq=3)
    assert resume_resp["ok"] is True
    assert resume_resp["saved_questions"]["Q1"]["seq"] == 2
    reopened.close()


def test_group_commit_batches_concurrent_writes(tmp_path: Path) -> None:
    db_path = tmp_path / "group.db"
    store = ExamStore(
        db_path,
        flush_policy="group_commit",
        group_commit_ms=25.0,
        group_commit_max_batch=64,
    )
    mgr = SessionManager(store, default_duration_s=120.0)
    tokens = [mgr.login(f"stu-{i}", "CSC340-MIDTERM", seq=1)[1] for i in range(20)]

    before_commits = store.stats()["commits_total"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
        futs = [
            pool.submit(mgr.save_answer, tok, "Q1", 2, f"ans-{idx}")
            for idx, tok in enumerate(tokens)
        ]
        results = [f.result(timeout=5.0) for f in futs]

    assert all(r["ok"] for r in results)
    after_commits = store.stats()["commits_total"]
    # 20 concurrent saves should batch into strictly fewer than 20 fsync commits.
    assert after_commits - before_commits < 20
    assert store.count_all_saved_answers() == 20
    store.close()


def test_submit_idempotency_and_post_submit_guard(tmp_path: Path) -> None:
    store = ExamStore(tmp_path / "submit.db", flush_policy="per_save")
    mgr = SessionManager(store, default_duration_s=60.0)
    _, token = mgr.login("stu-sub", "CSC340-MIDTERM", seq=1)
    assert mgr.save_answer(token, "Q1", 2, "C")["ok"] is True

    sub1 = mgr.submit(token, seq=3)
    assert sub1["ok"] is True
    assert sub1["status"] == "SUBMITTED"
    assert sub1["duplicate"] is False
    assert sub1["saved_count"] == 1

    sub2 = mgr.submit(token, seq=4)
    assert sub2["ok"] is True
    assert sub2["status"] == "SUBMITTED"
    assert sub2["duplicate"] is True

    late_save = mgr.save_answer(token, "Q2", 5, "D")
    assert late_save["ok"] is False
    assert late_save["error_code"] == ERR_ALREADY_SUBMITTED
    store.close()


def test_authoritative_timer_expiration(tmp_path: Path) -> None:
    store = ExamStore(tmp_path / "expire.db", flush_policy="per_save")
    mgr = SessionManager(store, default_duration_s=0.15)
    login1, token = mgr.login("stu-exp", "CSC340-MIDTERM", seq=1)
    assert login1["ok"] is True

    time.sleep(0.25)

    # Re-login must preserve original authoritative expiry, not reset the clock.
    login2, token2 = mgr.login("stu-exp", "CSC340-MIDTERM", seq=2)
    assert token2 == token
    assert login2["status"] == "EXPIRED"
    assert login2["remaining_s"] == 0.0

    save_resp = mgr.save_answer(token, "Q1", 3, "A")
    assert save_resp["ok"] is False
    assert save_resp["error_code"] == ERR_EXPIRED
    store.close()
