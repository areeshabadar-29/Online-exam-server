"""Record host/container hardware, OS/kernel, Python, Docker, and sysctl settings into SETTINGS.md."""

from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SETTINGS_PATH = ROOT / "SETTINGS.md"

LINUX_SYSCTL_KEYS = (
    "net.core.somaxconn",
    "net.ipv4.tcp_max_syn_backlog",
    "net.ipv4.tcp_syncookies",
    "net.ipv4.tcp_keepalive_time",
    "net.ipv4.tcp_keepalive_intvl",
    "net.ipv4.tcp_keepalive_probes",
    "net.ipv4.tcp_fin_timeout",
    "net.ipv4.tcp_congestion_control",
    "net.ipv4.tcp_available_congestion_control",
    "net.ipv4.ip_local_port_range",
)


def _run_short(cmd: list[str]) -> str:
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True, timeout=3.0)
        return out.strip()
    except Exception:
        return "unavailable"


def _total_memory_gb() -> str:
    try:
        import psutil  # type: ignore

        return f"{psutil.virtual_memory().total / (1024 ** 3):.2f} GiB"
    except Exception:
        pass
    meminfo = Path("/proc/meminfo")
    if meminfo.exists():
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("MemTotal:"):
                kb = int(line.split()[1])
                return f"{kb / (1024 ** 2):.2f} GiB"
    if sys.platform == "win32":
        try:
            import ctypes

            class MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                return f"{stat.ullTotalPhys / (1024 ** 3):.2f} GiB"
        except Exception:
            pass
    return "unknown"


def collect_settings() -> dict[str, object]:
    if os.environ.get("HOST_DOCKER_VERSION"):
        docker_ver = os.environ["HOST_DOCKER_VERSION"]
    elif shutil.which("docker"):
        docker_ver = _run_short(["docker", "--version"])
    elif Path("/.dockerenv").exists():
        docker_ver = "Running inside Docker container (host Docker Engine)"
    else:
        docker_ver = "not installed"
    sysctls: dict[str, str] = {}
    tools: dict[str, str] = {}
    if sys.platform.startswith("linux"):
        for key in LINUX_SYSCTL_KEYS:
            proc_path = Path("/proc/sys") / key.replace(".", "/")
            if proc_path.exists():
                sysctls[key] = proc_path.read_text(encoding="utf-8", errors="ignore").strip()
            else:
                sysctls[key] = _run_short(["sysctl", "-n", key])
        for tool_name, ver_args in (
            ("tc", ["tc", "-V"]),
            ("tcpdump", ["tcpdump", "--version"]),
            ("iperf3", ["iperf3", "--version"]),
            ("iptables", ["iptables", "--version"]),
            ("hping3", ["hping3", "--version"]),
        ):
            if shutil.which(tool_name):
                tools[tool_name] = _run_short(ver_args).splitlines()[0]
    return {
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "system": platform.system(),
        "release": platform.release(),
        "version": platform.version(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count() or 1,
        "memory": _total_memory_gb(),
        "python": platform.python_version(),
        "docker": docker_ver,
        "sysctls": sysctls,
        "tools": tools,
    }


def append_settings(tag: str, settings_path: Path = DEFAULT_SETTINGS_PATH) -> Path:
    info = collect_settings()
    lines: list[str] = []
    if not settings_path.exists() or settings_path.stat().st_size == 0:
        lines.extend(
            [
                "# Environment & System Settings Log",
                "",
                "Appended automatically at the start of every experiment run (Task B3).",
                "",
            ]
        )

    lines.extend(
        [
            f"## Run `{tag}` — {info['timestamp_utc']}",
            "",
            "| Property | Value |",
            "| :--- | :--- |",
            f"| OS / Kernel | `{info['system']} {info['release']}` ({info['machine']}) |",
            f"| OS Version | `{info['version']}` |",
            f"| Logical CPUs | `{info['cpu_count']}` |",
            f"| Total RAM | `{info['memory']}` |",
            f"| Python | `{info['python']}` |",
            f"| Docker | `{info['docker']}` |",
        ]
    )

    sysctls = info["sysctls"]
    if isinstance(sysctls, dict) and sysctls:
        for k, v in sysctls.items():
            lines.append(f"| `{k}` | `{v}` |")
    else:
        lines.append("| Linux `sysctl` | `N/A on non-Linux host (Docker/Linux VM required for tc/sysctl)` |")

    tools = info.get("tools")
    if isinstance(tools, dict) and tools:
        for tname, tver in tools.items():
            lines.append(f"| Tool `{tname}` | `{tver}` |")

    lines.append("")
    with settings_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write("\n".join(lines))
    return settings_path


def main() -> None:
    parser = argparse.ArgumentParser(description="Append runtime settings to SETTINGS.md")
    parser.add_argument("--tag", default="manual", help="Run label for this entry")
    parser.add_argument("--out", default=str(DEFAULT_SETTINGS_PATH), help="Path to SETTINGS.md")
    args = parser.parse_args()
    out = append_settings(args.tag, Path(args.out))
    print(f"Recorded settings for '{args.tag}' to {out}")


if __name__ == "__main__":
    main()
