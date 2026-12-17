"""Tests for the Live Online-Exam Demo Dashboard HTTP-to-TCP bridge."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

from demo_ui.app import ExamDemoBridge, create_demo_http_server


_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_get(url: str) -> tuple[int, str]:
    with _NO_PROXY_OPENER.open(url, timeout=5.0) as resp:
        return resp.status, resp.read().decode("utf-8")


def _http_post(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with _NO_PROXY_OPENER.open(req, timeout=8.0) as resp:
        return json.loads(resp.read().decode("utf-8"))


def test_demo_ui_exam_crash_resume_and_submit(tmp_path: Path) -> None:
    bridge = ExamDemoBridge(
        db_path=tmp_path / "demo.db",
        server_script="server_async.py",
        flush_policy="group_commit",
        auto_start=True,
    )
    httpd = create_demo_http_server(bridge, host="127.0.0.1", port=0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"

    try:
        code, html = _http_get(f"{base}/")
        assert code == 200
        assert "CSC340 Online Examination Portal" in html

        login_res = _http_post(
            f"{base}/api/login",
            {"student_id": "demo-stu-1", "exam_id": "CSC340-MIDTERM", "group": "lab"},
        )
        assert login_res["response"]["ok"] is True
        token = login_res["response"]["token"]

        paper_res = _http_post(f"{base}/api/paper", {})
        assert paper_res["response"]["ok"] is True
        assert len(paper_res["response"]["questions"]) == 10

        save_res = _http_post(
            f"{base}/api/save", {"question_id": "Q1", "answer": "B"}
        )
        assert save_res["response"]["ok"] is True
        assert save_res["response"]["duplicate"] is False

        replay_res = _http_post(f"{base}/api/replay-last", {})
        assert replay_res["response"]["ok"] is True
        assert replay_res["response"]["duplicate"] is True

        crash_res = _http_post(f"{base}/api/server/crash", {})
        assert crash_res["state"]["server"]["alive"] is False
        assert crash_res["state"]["server"]["crash_count"] == 1

        restart_res = _http_post(f"{base}/api/server/restart", {})
        assert restart_res["state"]["server"]["alive"] is True

        resume_res = _http_post(f"{base}/api/resume", {"token": token})
        assert resume_res["response"]["ok"] is True
        assert "Q1" in resume_res["response"]["saved_questions"]

        submit_res = _http_post(f"{base}/api/submit", {})
        assert submit_res["response"]["ok"] is True
        assert submit_res["response"]["status"] == "SUBMITTED"
        assert submit_res["state"]["client"]["tcp_connected"] is False
        assert submit_res["state"]["db"]["total_saved_rows"] == 1
    finally:
        httpd.shutdown()
        httpd.server_close()
        bridge.close()
