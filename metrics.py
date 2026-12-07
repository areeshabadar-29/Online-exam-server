"""Thread-safe observability counters, latency histograms, and CSV request logging."""

from __future__ import annotations

import csv
import math
import threading
import time
from collections import Counter, deque
from pathlib import Path
from typing import Any


class MetricsCollector:
    """Tracks server counters, per-request latencies, and optional structured CSV logs."""

    CSV_COLUMNS = [
        "timestamp",
        "client_id",
        "group",
        "request_type",
        "latency_ms",
        "result",
        "error_code",
        "duplicate",
    ]

    def __init__(
        self,
        csv_path: str | Path | None = None,
        *,
        max_samples: int = 20000,
    ) -> None:
        self._lock = threading.Lock()
        self.connections_active = 0
        self.connections_total = 0
        self.accepts_total = 0
        self.rejected_busy = 0
        self.errors_total = 0
        self.errors_by_code: Counter[str] = Counter()
        self.requests_by_type: Counter[str] = Counter()
        self.in_flight = 0
        self.queue_length = 0
        self.saves_total = 0
        self.saves_duplicate = 0
        self.submits_total = 0
        self.resumes_total = 0
        self._latencies_ms: deque[float] = deque(maxlen=max_samples)

        self._csv_file = None
        self._csv_writer = None
        if csv_path is not None:
            path = Path(csv_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            is_new = not path.exists() or path.stat().st_size == 0
            self._csv_file = path.open("a", newline="", encoding="utf-8")
            self._csv_writer = csv.writer(self._csv_file)
            if is_new:
                self._csv_writer.writerow(self.CSV_COLUMNS)
                self._csv_file.flush()

    def on_accept(self) -> None:
        with self._lock:
            self.accepts_total += 1
            self.connections_total += 1
            self.connections_active += 1

    def on_disconnect(self) -> None:
        with self._lock:
            if self.connections_active > 0:
                self.connections_active -= 1

    def on_rejected_busy(self) -> None:
        with self._lock:
            self.rejected_busy += 1
            self.errors_total += 1
            self.errors_by_code["BUSY"] += 1

    def set_queue_length(self, qlen: int) -> None:
        with self._lock:
            self.queue_length = max(0, qlen)

    def inc_in_flight(self, delta: int) -> None:
        with self._lock:
            self.in_flight = max(0, self.in_flight + delta)

    def record_request(
        self,
        *,
        client_id: str,
        group: str,
        request_type: str,
        latency_ms: float,
        ok: bool,
        error_code: str = "",
        duplicate: bool = False,
    ) -> None:
        now = time.time()
        result_str = "ok" if ok else "error"
        with self._lock:
            self.requests_by_type[request_type] += 1
            self._latencies_ms.append(latency_ms)
            if ok:
                if request_type == "SAVE":
                    self.saves_total += 1
                    if duplicate:
                        self.saves_duplicate += 1
                elif request_type == "SUBMIT":
                    self.submits_total += 1
                elif request_type == "RESUME":
                    self.resumes_total += 1
            else:
                self.errors_total += 1
                if error_code:
                    self.errors_by_code[error_code] += 1
                    if error_code == "BUSY":
                        self.rejected_busy += 1

            if self._csv_writer is not None and self._csv_file is not None:
                self._csv_writer.writerow(
                    [
                        f"{now:.6f}",
                        client_id,
                        group,
                        request_type,
                        f"{latency_ms:.3f}",
                        result_str,
                        error_code,
                        int(duplicate),
                    ]
                )

    def flush(self) -> None:
        with self._lock:
            if self._csv_file is not None:
                self._csv_file.flush()

    def close(self) -> None:
        with self._lock:
            if self._csv_file is not None:
                self._csv_file.flush()
                self._csv_file.close()
                self._csv_file = None
                self._csv_writer = None

    @staticmethod
    def _percentile(sorted_vals: list[float], pct: float) -> float:
        if not sorted_vals:
            return 0.0
        idx = (len(sorted_vals) - 1) * (pct / 100.0)
        lo = math.floor(idx)
        hi = math.ceil(idx)
        if lo == hi:
            return sorted_vals[lo]
        return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (idx - lo)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            samples = sorted(self._latencies_ms)
            count = len(samples)
            mean_ms = sum(samples) / count if count else 0.0
            return {
                "connections_active": self.connections_active,
                "connections_total": self.connections_total,
                "accepts_total": self.accepts_total,
                "rejected_busy": self.rejected_busy,
                "errors_total": self.errors_total,
                "errors_by_code": dict(self.errors_by_code),
                "requests_by_type": dict(self.requests_by_type),
                "in_flight": self.in_flight,
                "queue_length": self.queue_length,
                "saves_total": self.saves_total,
                "saves_duplicate": self.saves_duplicate,
                "submits_total": self.submits_total,
                "resumes_total": self.resumes_total,
                "latency_samples": count,
                "latency_mean_ms": round(mean_ms, 3),
                "latency_p50_ms": round(self._percentile(samples, 50), 3),
                "latency_p95_ms": round(self._percentile(samples, 95), 3),
                "latency_p99_ms": round(self._percentile(samples, 99), 3),
            }
