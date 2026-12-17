"""Generate crisp visual System Architecture / Docker Network Topology and Protocol State/Sequence diagrams."""

from __future__ import annotations

from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import FancyBboxPatch, FancyArrowPatch

ROOT = Path(__file__).resolve().parent.parent
FIG_DIR = ROOT / "figures"


def _box(
    ax: plt.Axes,
    x: float,
    y: float,
    w: float,
    h: float,
    title: str,
    subtitle: str = "",
    *,
    fc: str = "#f1f5f9",
    ec: str = "#1e3a5f",
    title_color: str = "#0f2942",
    lw: float = 1.6,
    title_size: float = 9.5,
    sub_size: float = 7.8,
) -> tuple[float, float, float, float]:
    patch = FancyBboxPatch(
        (x, y),
        w,
        h,
        boxstyle="round,pad=0.015,rounding_size=0.025",
        facecolor=fc,
        edgecolor=ec,
        linewidth=lw,
    )
    ax.add_patch(patch)
    if subtitle:
        ax.text(x + w / 2, y + h * 0.68, title, ha="center", va="center", fontsize=title_size, fontweight="bold", color=title_color)
        ax.text(x + w / 2, y + h * 0.30, subtitle, ha="center", va="center", fontsize=sub_size, color="#334155")
    else:
        ax.text(x + w / 2, y + h / 2, title, ha="center", va="center", fontsize=title_size, fontweight="bold", color=title_color)
    return (x, y, w, h)


def _arrow(
    ax: plt.Axes,
    p1: tuple[float, float],
    p2: tuple[float, float],
    label: str = "",
    *,
    color: str = "#1e3a5f",
    rad: float = 0.0,
    style: str = "-|>",
    ls: str = "-",
    lx: float | None = None,
    ly: float | None = None,
) -> None:
    arr = FancyArrowPatch(
        p1,
        p2,
        arrowstyle=style,
        mutation_scale=12,
        linewidth=1.4,
        linestyle=ls,
        color=color,
        connectionstyle=f"arc3,rad={rad}",
    )
    ax.add_patch(arr)
    if label:
        mx = lx if lx is not None else (p1[0] + p2[0]) / 2
        my = ly if ly is not None else (p1[1] + p2[1]) / 2
        ax.text(
            mx,
            my,
            label,
            ha="center",
            va="center",
            fontsize=7.3,
            color=color,
            bbox=dict(boxstyle="round,pad=0.15", facecolor="white", edgecolor="none", alpha=0.88),
        )


def make_architecture_and_topology() -> Path:
    fig, ax = plt.subplots(figsize=(11.5, 6.2), dpi=200)
    ax.set_xlim(0, 1)
    ax.set_ylim(0, 1)
    ax.axis("off")

    ax.text(
        0.5,
        0.96,
        "System Architecture & Isolated 6-Container Docker Network Topology (labnet/)",
        ha="center",
        va="center",
        fontsize=12.5,
        fontweight="bold",
        color="#0f2942",
    )

    # Left column: 4 isolated client/attacker networks + loadgen
    _box(ax, 0.02, 0.72, 0.25, 0.16, "clients-lab (50%)", "172.28.20.10-12 (lab_net)\ntc: 100 Mbps, 2ms, 0% loss", fc="#e0f2fe", ec="#0369a1")
    _box(ax, 0.02, 0.52, 0.25, 0.16, "clients-hostel (30%)", "172.28.30.10-12 (hostel_net)\ntc: 10 Mbps, 15ms, 0.1% loss", fc="#ecfeff", ec="#0e7490")
    _box(ax, 0.02, 0.32, 0.25, 0.16, "clients-mobile (20%)", "172.28.40.10-12 (mobile_net)\ntc: 2 Mbps, 60±20ms, 2% loss", fc="#fef3c7", ec="#b45309")
    _box(ax, 0.02, 0.10, 0.25, 0.16, "attacker (Isolated Lab)", "172.28.50.10 (attack_net)\nhping3 SYN flood (RST dropped)", fc="#fee2e2", ec="#b91c1c")

    # Center: Router (DNAT + SNAT + tc)
    _box(
        ax,
        0.34,
        0.32,
        0.22,
        0.46,
        "exam-router\n(NET_ADMIN, cpuset=0)",
        "5x internal:true bridges\n\nPREROUTING DNAT:\n.20/.30/.40/.50.2 -> 172.28.10.10\n\nPOSTROUTING SNAT:\nlab -> 172.28.10.2 (Shared NAT)\nhostel -> 172.28.10.3\nmobile -> 172.28.10.4\nattack -> 172.28.10.5\n\nDownlink tc (tbf + netem)",
        fc="#f8fafc",
        ec="#334155",
        sub_size=7.4,
    )

    # Arrows clients -> router
    _arrow(ax, (0.27, 0.80), (0.34, 0.68), "loadgen", color="#0369a1")
    _arrow(ax, (0.27, 0.60), (0.34, 0.57), "TCP:9000", color="#0e7490")
    _arrow(ax, (0.27, 0.40), (0.34, 0.46), "tc + netem", color="#b45309")
    _arrow(ax, (0.27, 0.18), (0.34, 0.36), "SYN flood", color="#b91c1c", ls="--")

    # Right side: Exam Server internals + Demo UI
    outer = FancyBboxPatch(
        (0.63, 0.10),
        0.35,
        0.79,
        boxstyle="round,pad=0.015,rounding_size=0.025",
        facecolor="#f8fafc",
        edgecolor="#0f2942",
        linewidth=1.8,
    )
    ax.add_patch(outer)
    ax.text(0.805, 0.86, "exam-server (172.28.10.10:9000, server_net)", ha="center", va="center", fontsize=9.2, fontweight="bold", color="#0f2942")

    _box(ax, 0.655, 0.70, 0.30, 0.12, "TCP Listener & Limits (limits.py)", "somaxconn=1024, syncookies=1, TCP_NODELAY=1\nmax_prelogin_per_ip=600, 1-conn/token, BUSY", fc="#e0e7ff", ec="#3730a3", sub_size=7.2)
    _box(ax, 0.655, 0.52, 0.30, 0.13, "V3 Asyncio Event Loop (server_async.py)", "2,000+ persistent sockets (~68 MB RSS, 66 thr)\n!I 4-byte length-prefixed JSON (protocol.py)", fc="#dbeafe", ec="#1d4ed8", sub_size=7.2)
    _box(ax, 0.655, 0.33, 0.30, 0.13, "SessionManager & Metrics (session.py)", "Authoritative expires_at, idempotent SAVE/SUBMIT\nCapped 64-thread executor + CSV telemetry", fc="#dcfce7", ec="#15803d", sub_size=7.2)
    _box(ax, 0.655, 0.13, 0.30, 0.14, "SQLite WAL Writer Thread (store.py)", "PRAGMA journal_mode=WAL, synchronous=FULL\ngroup_commit (5ms, batch=512, SAVEPOINTs)\nCOMMIT strictly BEFORE ACK", fc="#fef9c3", ec="#a16207", sub_size=7.1)

    _arrow(ax, (0.56, 0.55), (0.655, 0.75), "server_net\n172.28.10.0/24", color="#0f2942", lx=0.60, ly=0.69)
    _arrow(ax, (0.805, 0.70), (0.805, 0.65))
    _arrow(ax, (0.805, 0.52), (0.805, 0.46))
    _arrow(ax, (0.805, 0.33), (0.805, 0.27))

    # Live Demo UI callout bottom-center
    _box(ax, 0.34, 0.10, 0.22, 0.14, "demo_ui/ HTTP-to-TCP Bridge", "Browser Portal :8080\nLive SIGKILL & RESUME demo", fc="#fae8ff", ec="#86198f", sub_size=7.3)
    _arrow(ax, (0.56, 0.17), (0.655, 0.56), "raw TCP\nframes", color="#86198f", ls=":", lx=0.60, ly=0.35)

    out = FIG_DIR / "architecture_topology.png"
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)
    return out


def make_protocol_state_and_sequence() -> Path:
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11.8, 5.0), dpi=200, gridspec_kw={"width_ratios": [1.0, 1.35]})

    # Left subplot: Session State Machine
    ax1.set_xlim(0, 1)
    ax1.set_ylim(0, 1)
    ax1.axis("off")
    ax1.set_title("Session State Machine (session.py)", fontsize=10.5, fontweight="bold", color="#0f2942", pad=8)

    _box(ax1, 0.30, 0.80, 0.40, 0.12, "Unauthenticated", "TCP Connected\n(prelogin_timeout=5s)", fc="#f1f5f9", ec="#475569", sub_size=7.2)
    _box(ax1, 0.28, 0.48, 0.44, 0.14, "ACTIVE Session", "Fixed expires_at stored in SQLite\nGET_PAPER / SAVE / HEARTBEAT / RESUME", fc="#dbeafe", ec="#1d4ed8", sub_size=7.0)
    _box(ax1, 0.05, 0.14, 0.40, 0.14, "SUBMITTED", "Durable WAL COMMIT\nReplay returns cached ACK\nSAVE -> ALREADY_SUBMITTED", fc="#dcfce7", ec="#15803d", sub_size=7.0)
    _box(ax1, 0.55, 0.14, 0.40, 0.14, "EXPIRED", "Server clock >= expires_at\nRead-only / rejects SAVE", fc="#fee2e2", ec="#b91c1c", sub_size=7.0)

    _arrow(ax1, (0.50, 0.80), (0.50, 0.62), "LOGIN", lx=0.58, ly=0.71)
    _arrow(ax1, (0.72, 0.58), (0.72, 0.51), "SAVE / RESUME\n(idempotent seq)", rad=-1.4, color="#1d4ed8", lx=0.86, ly=0.55)
    _arrow(ax1, (0.40, 0.48), (0.28, 0.28), "SUBMIT", color="#15803d", lx=0.25, ly=0.39)
    _arrow(ax1, (0.60, 0.48), (0.72, 0.28), "timeout", color="#b91c1c", lx=0.76, ly=0.39)

    # Right subplot: Protocol Crash & Commit Sequence
    ax2.set_xlim(0, 1)
    ax2.set_ylim(0, 1)
    ax2.axis("off")
    ax2.set_title("Protocol Framing, Pre-ACK Durability & SIGKILL Recovery", fontsize=10.5, fontweight="bold", color="#0f2942", pad=8)

    cols = [(0.16, "Client"), (0.50, "Exam Server (V3)"), (0.84, "SQLite WAL Writer")]
    for cx, name in cols:
        _box(ax2, cx - 0.12, 0.86, 0.24, 0.09, name, fc="#e2e8f0", ec="#0f2942", title_size=8.6)
        ax2.plot([cx, cx], [0.06, 0.86], color="#94a3b8", linestyle="--", linewidth=1.1)

    steps = [
        (0.79, 0.16, 0.50, "LOGIN(seq=1, stu_id)", "#1e3a5f", 0.02),
        (0.73, 0.50, 0.84, "INSERT session + expires_at", "#a16207", 0.02),
        (0.67, 0.84, 0.50, "COMMIT ok (fsync)", "#15803d", 0.02),
        (0.61, 0.50, 0.16, "ACK(token, remaining_s)", "#1d4ed8", 0.02),
        (0.53, 0.16, 0.50, "SAVE(seq=2, Q1, 'B')", "#1e3a5f", 0.02),
        (0.47, 0.50, 0.84, "BEGIN + SAVEPOINT; INSERT", "#a16207", 0.02),
        (0.40, 0.84, 0.50, "group_commit COMMIT (before ACK!)", "#15803d", 0.02),
        (0.34, 0.50, 0.16, "ACK(seq=2, dup=false)", "#1d4ed8", 0.02),
    ]
    for y, x1, x2, lbl, col, dy in steps:
        _arrow(ax2, (x1, y), (x2, y), lbl, color=col, ly=y + dy)

    # Crash banner
    ax2.add_patch(FancyBboxPatch((0.08, 0.23), 0.84, 0.055, boxstyle="round,pad=0.008", facecolor="#fee2e2", edgecolor="#dc2626", lw=1.2))
    ax2.text(0.50, 0.258, "Server killed abruptly (SIGKILL / kill -9) & restarted on same WAL DB", ha="center", va="center", fontsize=7.6, fontweight="bold", color="#991b1b")

    _arrow(ax2, (0.16, 0.18), (0.50, 0.18), "RESUME(seq=3, token)", color="#1e3a5f", ly=0.20)
    _arrow(ax2, (0.50, 0.13), (0.16, 0.13), "ACK(saved={Q1: seq 2}, 0 lost)", color="#15803d", ly=0.15)
    _arrow(ax2, (0.16, 0.075), (0.50, 0.075), "SUBMIT(seq=4) -> ACK -> Client FIN", color="#0f2942", ly=0.095)

    out = FIG_DIR / "protocol_flows.png"
    fig.tight_layout()
    fig.savefig(out, dpi=200)
    plt.close(fig)
    return out


def main() -> None:
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    p1 = make_architecture_and_topology()
    p2 = make_protocol_state_and_sequence()
    print(f"Generated {p1} and {p2}")


if __name__ == "__main__":
    main()
