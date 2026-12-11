"""Cross-platform transport & resource capture helper (Task B6).

On Linux/Docker: samples `ss -s`, `ss -ltn`, `ss -ti`, `ss -tm`, `ss -o`, `nstat -az`,
`/proc/net/sockstat`, and `pidstat`/`top` every interval, and optionally manages `tcpdump`.
On Windows: samples `netstat -ano -p TCP` state counts into JSONL so TIME_WAIT and
connection-state timelines are measured natively.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

_STATE_RE = re.compile(r"\b(ESTABLISHED|TIME_WAIT|SYN_SENT|SYN_RECEIVED|FIN_WAIT_1|FIN_WAIT_2|CLOSE_WAIT|LAST_ACK|CLOSING|LISTENING)\b")


def parse_ss_summary(text: str) -> dict[str, int]:
    """Extract socket counts from `ss -s` output."""
    counts: dict[str, int] = {}
    m_est = re.search(r"estab\s+(\d+)", text)
    m_tw = re.search(r"timewait\s+(\d+)", text)
    m_syn = re.search(r"synrecv\s+(\d+)", text)
    if m_est:
        counts["ESTABLISHED"] = int(m_est.group(1))
    if m_tw:
        counts["TIME_WAIT"] = int(m_tw.group(1))
    if m_syn:
        counts["SYN_RECV"] = int(m_syn.group(1))
    return counts


def parse_nstat_counters(text: str) -> dict[str, int]:
    """Parse key TCP counters from `nstat -az` output."""
    wanted = {
        "TcpExtListenOverflows",
        "TcpExtListenDrops",
        "TcpRetransSegs",
        "TcpExtTCPTimeouts",
        "TcpExtTCPSynRetrans",
        "TcpActiveOpens",
        "TcpPassiveOpens",
    }
    out: dict[str, int] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in wanted:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                pass
    return out


def parse_windows_netstat(text: str, port: int | None = None) -> dict[str, int]:
    """Count TCP socket states from Windows `netstat -ano -p TCP` output."""
    counts: Counter[str] = Counter()
    port_token = f":{port}" if port is not None else None
    for line in text.splitlines():
        if "TCP" not in line:
            continue
        if port_token and port_token not in line:
            continue
        m = _STATE_RE.search(line)
        if m:
            counts[m.group(1)] += 1
    return dict(counts)


class SystemCapture:
    """Background sampler for socket stats, nstat, sockstat, CPU/pidstat, and tcpdump."""

    def __init__(
        self,
        out_dir: Path,
        *,
        port: int | None = None,
        interval_s: float = 1.0,
        enable_tcpdump: bool = False,
        pcap_name: str = "trace.pcap",
        pid: int | None = None,
    ) -> None:
        self.out_dir = Path(out_dir)
        self.captures_dir = self.out_dir / "captures"
        self.port = port
        self.interval_s = max(0.2, interval_s)
        self.enable_tcpdump = enable_tcpdump
        self.pcap_path = self.captures_dir / pcap_name
        self.pid = pid
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._tcpdump_proc: subprocess.Popen[bytes] | None = None
        self.samples: list[dict[str, Any]] = []

    def __enter__(self) -> "SystemCapture":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def start(self) -> None:
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        if (
            self.enable_tcpdump
            and sys.platform.startswith("linux")
            and shutil.which("tcpdump")
        ):
            cmd = ["tcpdump", "-i", "any", "-nn", "-w", str(self.pcap_path)]
            if self.port is not None:
                cmd.extend(["port", str(self.port)])
            try:
                self._tcpdump_proc = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
            except Exception:
                self._tcpdump_proc = None

        self._stop.clear()
        self._thread = threading.Thread(target=self._sample_loop, daemon=True)
        self._thread.start()

    @staticmethod
    def _cmd_out(cmd: list[str]) -> str:
        try:
            return subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=2.0)
        except Exception:
            return ""

    def _sample_once_linux(self, t_rel: float) -> dict[str, Any]:
        ss_s = self._cmd_out(["ss", "-s"]) if shutil.which("ss") else ""
        ss_ltn = self._cmd_out(["ss", "-ltn"]) if shutil.which("ss") else ""
        ss_ti = (
            self._cmd_out(["ss", "-ti", f"sport = :{self.port}" if self.port else ""])
            if shutil.which("ss")
            else ""
        )
        ss_tm = self._cmd_out(["ss", "-tm"]) if shutil.which("ss") else ""
        ss_o = self._cmd_out(["ss", "-o"]) if shutil.which("ss") else ""
        nstat_out = self._cmd_out(["nstat", "-az"]) if shutil.which("nstat") else ""
        sockstat = ""
        sockstat_path = Path("/proc/net/sockstat")
        if sockstat_path.exists():
            sockstat = sockstat_path.read_text(encoding="utf-8", errors="ignore")
        proc_out = ""
        if shutil.which("pidstat") and self.pid:
            proc_out = self._cmd_out(["pidstat", "-p", str(self.pid), "1", "1"])
        elif shutil.which("top"):
            proc_out = self._cmd_out(["top", "-b", "-n", "1"])

        with (self.captures_dir / "ss_s.log").open("a", encoding="utf-8") as fh:
            fh.write(f"--- t={t_rel:.2f}s ---\n{ss_s}\n")
        with (self.captures_dir / "ss_ltn.log").open("a", encoding="utf-8") as fh:
            fh.write(f"--- t={t_rel:.2f}s ---\n{ss_ltn}\n")
        if ss_ti:
            with (self.captures_dir / "ss_ti.log").open("a", encoding="utf-8") as fh:
                fh.write(f"--- t={t_rel:.2f}s ---\n{ss_ti}\n")
        if ss_tm:
            with (self.captures_dir / "ss_tm.log").open("a", encoding="utf-8") as fh:
                fh.write(f"--- t={t_rel:.2f}s ---\n{ss_tm}\n")
        if ss_o:
            with (self.captures_dir / "ss_o.log").open("a", encoding="utf-8") as fh:
                fh.write(f"--- t={t_rel:.2f}s ---\n{ss_o}\n")
        if nstat_out:
            with (self.captures_dir / "nstat.log").open("a", encoding="utf-8") as fh:
                fh.write(f"--- t={t_rel:.2f}s ---\n{nstat_out}\n")
        if sockstat:
            with (self.captures_dir / "sockstat.log").open("a", encoding="utf-8") as fh:
                fh.write(f"--- t={t_rel:.2f}s ---\n{sockstat}\n")
        if proc_out:
            with (self.captures_dir / "proc_usage.log").open("a", encoding="utf-8") as fh:
                fh.write(f"--- t={t_rel:.2f}s ---\n{proc_out}\n")

        states = parse_ss_summary(ss_s)
        nstat_vals = parse_nstat_counters(nstat_out)
        return {"t_s": round(t_rel, 3), "states": states, "nstat": nstat_vals}

    def _sample_once_windows(self, t_rel: float) -> dict[str, Any]:
        out = self._cmd_out(["netstat", "-ano", "-p", "TCP"])
        states_port = parse_windows_netstat(out, port=self.port)
        states_all = parse_windows_netstat(out, port=None)
        sample = {
            "t_s": round(t_rel, 3),
            "states": states_port,
            "states_total": states_all,
            "nstat": {},
        }
        with (self.captures_dir / "netstat_states.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(sample) + "\n")
        return sample

    def _sample_loop(self) -> None:
        t0 = time.monotonic()
        while not self._stop.is_set():
            t_rel = time.monotonic() - t0
            if sys.platform.startswith("linux"):
                sample = self._sample_once_linux(t_rel)
            else:
                sample = self._sample_once_windows(t_rel)
            self.samples.append(sample)
            self._stop.wait(self.interval_s)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        if self._tcpdump_proc is not None:
            try:
                self._tcpdump_proc.terminate()
                self._tcpdump_proc.wait(timeout=3.0)
            except Exception:
                try:
                    self._tcpdump_proc.kill()
                except Exception:
                    pass
            self._tcpdump_proc = None

        peak_tw = max((int(s["states"].get("TIME_WAIT", 0)) for s in self.samples), default=0)
        peak_est = max((int(s["states"].get("ESTABLISHED", 0)) for s in self.samples), default=0)
        last_nstat = self.samples[-1]["nstat"] if self.samples else {}
        summary = {
            "samples": len(self.samples),
            "peak_time_wait": peak_tw,
            "peak_established": peak_est,
            "last_nstat": last_nstat,
            "timeline": self.samples,
        }
        (self.captures_dir / "capture_summary.json").write_text(
            json.dumps(summary, indent=2), encoding="utf-8"
        )
        return summary
