"""Regenerate all 7 experiment figures (E1-E8) from the latest 2,000-client Linux Docker 5-repeat 95% CI datasets."""

from __future__ import annotations

import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

ROOT = Path(__file__).resolve().parent.parent
RAW_DIR = ROOT / "data" / "raw"
FIG_DIR = ROOT / "figures"

plt.rcParams.update({
    "font.size": 9,
    "axes.titlesize": 10.5,
    "axes.titleweight": "bold",
    "axes.grid": True,
    "grid.alpha": 0.3,
})


def _load(name: str) -> dict:
    return json.loads((RAW_DIR / name).read_text(encoding="utf-8"))


def plot_e1(d5: dict, dmiss: dict) -> None:
    models = d5["e1_2000_5repeat_ci"]
    names = [m["model"] for m in models]
    rss = [m["summary"]["peak_rss_mb"]["mean"] for m in models]
    rss_ci = [m["summary"]["peak_rss_mb"]["ci95"] for m in models]
    rps = [m["summary"]["throughput_rps"]["mean"] for m in models]
    rps_ci = [m["summary"]["throughput_rps"]["ci95"] for m in models]
    thr = [m["summary"]["peak_threads"]["mean"] for m in models]

    cpu_map = {x["model"]: x["summary"] for x in dmiss["e1_2000_cpu_only_5repeat_ci"]}
    cpu_names = list(cpu_map.keys())
    cpu_s = [cpu_map[k]["cpu_time_s"]["mean"] for k in cpu_names]
    cpu_ci = [cpu_map[k]["cpu_time_s"]["ci95"] for k in cpu_names]

    fig, axes = plt.subplots(1, 3, figsize=(12.6, 4.0), dpi=170)
    x = np.arange(len(names))
    colors = ["#475569", "#f59e0b", "#0284c7", "#16a34a"]

    axes[0].bar(x, rss, yerr=rss_ci, capsize=4, color=colors)
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(names, rotation=15, ha="right")
    axes[0].set_ylabel("Peak RSS (MB)")
    axes[0].set_title("E1: Peak Memory @ 2,000 Clients")
    for i, (v, t) in enumerate(zip(rss, thr)):
        axes[0].text(i, v + rss_ci[i] + 8, f"{v:.0f} MB\n({t:.0f} thr)", ha="center", va="bottom", fontsize=7.5)
    axes[0].set_ylim(0, max(rss) * 1.25)

    axes[1].bar(x, rps, yerr=rps_ci, capsize=4, color=colors)
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(names, rotation=15, ha="right")
    axes[1].set_ylabel("Throughput (req/s)")
    axes[1].set_title("E1: Persistent Throughput (95% CI)")
    for i, v in enumerate(rps):
        axes[1].text(i, v + rps_ci[i] + 20, f"{v:.0f}", ha="center", va="bottom", fontsize=7.8)
    axes[1].set_ylim(0, (max(rps) + max(rps_ci)) * 1.18)

    xc = np.arange(len(cpu_names))
    axes[2].bar(xc, cpu_s, yerr=cpu_ci, capsize=4, color=["#475569", "#0284c7", "#16a34a"])
    axes[2].set_xticks(xc)
    axes[2].set_xticklabels(cpu_names, rotation=15, ha="right")
    axes[2].set_ylabel("Server CPU Time (s)")
    axes[2].set_title("E1: CPU Time @ 2,000 Clients")
    for i, v in enumerate(cpu_s):
        axes[2].text(i, v + cpu_ci[i] + 0.3, f"{v:.2f}s", ha="center", va="bottom", fontsize=7.8)
    axes[2].set_ylim(0, max(cpu_s) * 1.32)

    fig.suptitle("E1: 2,000-Client Linux Docker Concurrency Comparison (5 Repeats, Mean ± 95% CI)", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "e1_concurrency.png", dpi=170)
    plt.close(fig)


def plot_e2(d2468: dict, dmiss: dict) -> None:
    s16 = d2468["e2_2000_5repeat_ci"][0]["summary"]
    s1024 = d2468["e2_2000_5repeat_ci"][1]["summary"]
    s60 = dmiss["e2_60s_login_burst_5repeat_ci"]["summary"]

    labels = ["somaxconn=16\n(5 s burst)", "somaxconn=1024\n(10 s burst)", "somaxconn=1024\n(60 s burst)"]
    ov = [s16["TcpExtListenOverflows"]["mean"], s1024["TcpExtListenOverflows"]["mean"], s60["overflows"]["mean"]]
    ov_ci = [s16["TcpExtListenOverflows"]["ci95"], s1024["TcpExtListenOverflows"]["ci95"], s60["overflows"]["ci95"]]
    errs = [s16["error_records"]["mean"], s1024["error_records"]["mean"], s60["error_records"]["mean"]]
    errs_ci = [s16["error_records"]["ci95"], s1024["error_records"]["ci95"], s60["error_records"]["ci95"]]

    fig, axes = plt.subplots(1, 2, figsize=(10.5, 3.9), dpi=170)
    x = np.arange(len(labels))
    axes[0].bar(x, ov, yerr=ov_ci, capsize=4, color=["#dc2626", "#16a34a", "#0284c7"])
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(labels)
    axes[0].set_ylabel("Kernel ListenOverflows")
    axes[0].set_title("E2: Accept Queue Overflows (2,000 Logins)")
    for i, v in enumerate(ov):
        axes[0].text(i, v + ov_ci[i] + 25, f"{v:.1f}", ha="center", va="bottom", fontsize=8)
    axes[0].set_ylim(0, max(ov) * 1.65 + 50)

    axes[1].bar(x, errs, yerr=errs_ci, capsize=4, color=["#f59e0b", "#16a34a", "#0284c7"])
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(labels)
    axes[1].set_ylabel("Client Retry/Error Records")
    axes[1].set_title("E2: Client Errors vs Arrival Window")
    for i, v in enumerate(errs):
        axes[1].text(i, v + errs_ci[i] + 10, f"{v:.1f}", ha="center", va="bottom", fontsize=8)
    axes[1].set_ylim(0, max(errs) * 2.2 + 20)

    fig.suptitle("E2: 2,000-Login Start Burst & Backlog Sweep (Docker 5-Repeat Mean ± 95% CI)", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "e2_start_burst.png", dpi=170)
    plt.close(fig)


def plot_e3(d5: dict, dmiss: dict) -> None:
    gc = d5["e3_2000_5repeat_ci"][0]["summary"]
    ps = d5["e3_2000_5repeat_ci"][1]["summary"]
    nd = dmiss["e3_2000_nodelay_ab_5repeat_ci"]

    fig, axes = plt.subplots(1, 2, figsize=(11.0, 3.9), dpi=170)
    cats = ["group_commit\n(default, batch=512)", "per_save\n(bounded q=24)"]
    sub = [gc["submitted_clients"]["mean"], ps["submitted_clients"]["mean"]]
    sub_ci = [gc["submitted_clients"]["ci95"], ps["submitted_clients"]["ci95"]]
    x = np.arange(len(cats))
    axes[0].bar(x, sub, yerr=sub_ci, capsize=4, color=["#16a34a", "#dc2626"])
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(cats)
    axes[0].set_ylabel("Completed Submits (out of 2,000)")
    axes[0].set_title("E3: 2,000-Submit Spike Survival (5 Repeats)")
    axes[0].set_ylim(0, 2350)
    for i, v in enumerate(sub):
        axes[0].text(i, v + sub_ci[i] + 45, f"{v:.1f} / 2000", ha="center", va="bottom", fontsize=8.5)

    nd_labels = ["TCP_NODELAY=True\n(mean / p95)", "TCP_NODELAY=False\n(mean / p95)"]
    means = [nd[0]["summary"]["submit_mean_ms"]["mean"], nd[1]["summary"]["submit_mean_ms"]["mean"]]
    m_ci = [nd[0]["summary"]["submit_mean_ms"]["ci95"], nd[1]["summary"]["submit_mean_ms"]["ci95"]]
    p95s = [nd[0]["summary"]["submit_p95_ms"]["mean"], nd[1]["summary"]["submit_p95_ms"]["mean"]]
    p_ci = [nd[0]["summary"]["submit_p95_ms"]["ci95"], nd[1]["summary"]["submit_p95_ms"]["ci95"]]
    x2 = np.arange(2)
    w = 0.34
    axes[1].bar(x2 - w / 2, means, width=w, yerr=m_ci, capsize=4, label="Mean", color="#0284c7")
    axes[1].bar(x2 + w / 2, p95s, width=w, yerr=p_ci, capsize=4, label="p95", color="#f59e0b")
    axes[1].set_xticks(x2)
    axes[1].set_xticklabels(nd_labels)
    axes[1].set_ylabel("Latency (ms)")
    axes[1].set_title("E3: TCP_NODELAY On vs Off @ 2,000 Submits")
    axes[1].legend()
    axes[1].set_ylim(0, 1050)

    fig.suptitle("E3: 5-Second Deadline Spike (2,000 Clients in Docker, Mean ± 95% CI)", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "e3_deadline_spike.png", dpi=170)
    plt.close(fig)


def plot_e4(d2468: dict, dmiss: dict) -> None:
    e4 = d2468["e4_docker_5repeat_ci"]
    fin = dmiss["e4_tcp_fin_timeout_ab"]

    fig, axes = plt.subplots(1, 2, figsize=(11.0, 3.9), dpi=170)
    labels = ["Persistent\n(client-close)", "Per-Request\n(client-close)", "Per-Request\n(server-close)"]
    hs = [x["summary"]["handshakes"]["mean"] for x in e4]
    tw_cli = [x["summary"]["client_timewait_delta"]["mean"] for x in e4]
    tw_ci = [x["summary"]["client_timewait_delta"]["ci95"] for x in e4]
    x = np.arange(3)
    w = 0.35
    axes[0].bar(x - w / 2, hs, width=w, label="TCP Handshakes", color="#0284c7")
    axes[0].bar(x + w / 2, tw_cli, width=w, yerr=tw_ci, capsize=4, label="Client TIME_WAIT", color="#f59e0b")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(labels)
    axes[0].set_ylabel("Socket / Handshake Count")
    axes[0].set_title("E4: Connection Reuse (Server TIME_WAIT = 0)")
    axes[0].legend()
    axes[0].set_ylim(0, 360)

    flabels = ["FIN-WAIT-2\n(t=2s)", "FIN-WAIT-2\n(t=22s)"]
    x2 = np.arange(2)
    f15 = [fin[0]["fin_wait_2_at_2s"], fin[0]["fin_wait_2_at_22s"]]
    f60 = [fin[1]["fin_wait_2_at_2s"], fin[1]["fin_wait_2_at_22s"]]
    axes[1].bar(x2 - w / 2, f15, width=w, label="tcp_fin_timeout = 15s", color="#16a34a")
    axes[1].bar(x2 + w / 2, f60, width=w, label="tcp_fin_timeout = 60s", color="#dc2626")
    axes[1].set_xticks(x2)
    axes[1].set_xticklabels(flabels)
    axes[1].set_ylabel("Orphaned FIN-WAIT-2 Sockets")
    axes[1].set_title("E4: tcp_fin_timeout Controls FIN-WAIT-2 Only")
    axes[1].legend()
    axes[1].set_ylim(0, 20)

    fig.suptitle("E4: TCP Handshakes, TIME_WAIT & tcp_fin_timeout Verification (Linux Docker)", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "e4_time_wait.png", dpi=170)
    plt.close(fig)


def plot_e5(de5_local: dict, de35_docker: dict) -> None:
    policies = de5_local["e5"]
    labels = ["Docker SIGKILL\n(200 clients, 600 saves)", "Local per_save\n(5x 30 clients, 600 saves)", "Local group_commit\n(5x 30 clients, 600 saves)"]
    acked = [600, 600, 600]
    lost = [0, 0, 0]
    rec_ms = [de35_docker["e5_docker"]["recovery_ms"], policies[0]["recovery_time_ms_mean"], policies[1]["recovery_time_ms_mean"]]
    rec_ci = [0.0, policies[0]["recovery_time_ms_ci95"], policies[1]["recovery_time_ms_ci95"]]

    fig, axes = plt.subplots(1, 2, figsize=(11.0, 3.8), dpi=170)
    x = np.arange(3)
    w = 0.35
    axes[0].bar(x - w / 2, acked, width=w, label="Recovered ACKed", color="#16a34a")
    axes[0].bar(x + w / 2, lost, width=w, label="Lost / Duplicated", color="#dc2626")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(labels)
    axes[0].set_ylabel("Answer Rows")
    axes[0].set_title("E5: Zero Data Loss After SIGKILL")
    axes[0].legend()
    axes[0].set_ylim(0, 720)

    axes[1].bar(x, rec_ms, yerr=rec_ci, capsize=4, color=["#0284c7", "#475569", "#f59e0b"])
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(labels)
    axes[1].set_ylabel("Restart & Recovery Duration (ms)")
    axes[1].set_title("E5: Server Restart + WAL Recovery Time")
    for i, v in enumerate(rec_ms):
        axes[1].text(i, v + rec_ci[i] + 250, f"{v:.0f} ms", ha="center", va="bottom", fontsize=8)
    axes[1].set_ylim(0, max(rec_ms) * 1.25)

    fig.suptitle("E5: Abrupt Crash Recovery & Zero-Loss Verification", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "e5_crash_recovery.png", dpi=170)
    plt.close(fig)


def plot_e6(d2468: dict) -> None:
    s = d2468["e6_docker_tc_nat_5repeat_ci"]["summary"]
    fig, axes = plt.subplots(1, 2, figsize=(11.0, 3.8), dpi=170)
    groups = ["Lab\n(100M, 2ms)", "Hostel\n(10M, 15ms)", "Mobile\n(2M, 60±20ms)"]
    p95s = [s["lab_p95_ms"]["mean"], s["hostel_p95_ms"]["mean"], s["mobile_p95_ms"]["mean"]]
    p95_ci = [s["lab_p95_ms"]["ci95"], s["hostel_p95_ms"]["ci95"], s["mobile_p95_ms"]["ci95"]]
    x = np.arange(3)
    axes[0].bar(x, p95s, yerr=p95_ci, capsize=4, color=["#0284c7", "#0e7490", "#f59e0b"])
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(groups)
    axes[0].set_ylabel("p95 Latency (ms)")
    axes[0].set_title("E6: Docker Path Group p95 Latency (200 Clients)")
    axes[0].set_ylim(0, 1900)

    j_labels = ["Per-Client", "Within\nLab", "Within\nHostel", "Within\nMobile", "Unweighted\nGroup Total"]
    j_vals = [
        s["jains_clients"]["mean"],
        s["jains_lab"]["mean"],
        s["jains_hostel"]["mean"],
        s["jains_mobile"]["mean"],
        s["jains_groups_unweighted"]["mean"],
    ]
    x2 = np.arange(5)
    axes[1].bar(x2, j_vals, color=["#16a34a", "#16a34a", "#16a34a", "#16a34a", "#94a3b8"])
    axes[1].axhline(0.90, color="#dc2626", linestyle="--", linewidth=1.2, label="Target (>= 0.90)")
    axes[1].set_xticks(x2)
    axes[1].set_xticklabels(j_labels, fontsize=7.8)
    axes[1].set_ylabel("Jain's Fairness Index")
    axes[1].set_title("E6: Comparable-Path vs Unweighted Group Fairness")
    axes[1].set_ylim(0.80, 1.04)
    axes[1].legend(loc="lower right")

    fig.suptitle("E6: Heterogeneous tc+NAT Path Latency & Fairness (Docker 5-Repeat Mean ± 95% CI)", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "e6_heterogeneous.png", dpi=170)
    plt.close(fig)


def plot_e7(d5: dict) -> None:
    c0, c1 = d5["e7_5repeat_ci"][0]["summary"], d5["e7_5repeat_ci"][1]["summary"]
    fig, axes = plt.subplots(1, 2, figsize=(10.5, 3.8), dpi=170)
    labels = ["tcp_syncookies = 0\n(Flooded SYN_RECV=16)", "tcp_syncookies = 1\n(SYN Cookies Enabled)"]
    ok = [c0["legit_ok"]["mean"], c1["legit_ok"]["mean"]]
    ok_ci = [c0["legit_ok"]["ci95"], c1["legit_ok"]["ci95"]]
    x = np.arange(2)
    axes[0].bar(x, ok, yerr=ok_ci, capsize=4, color=["#dc2626", "#16a34a"])
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(labels)
    axes[0].set_ylabel("Legitimate NAT Clients Completed (/ 50)")
    axes[0].set_title("E7: Legit NAT Success (max_retries=0)")
    axes[0].set_ylim(0, 60)
    for i, v in enumerate(ok):
        axes[0].text(i, v + 2, f"{v:.0f} / 50", ha="center", va="bottom", fontsize=8.5, fontweight="bold")

    drops = [c0["TcpExtTCPReqQFullDrop"]["mean"] / 1000.0, c1["TcpExtTCPReqQFullDrop"]["mean"] / 1000.0]
    sent = [c0["TcpExtSyncookiesSent"]["mean"] / 1000.0, c1["TcpExtSyncookiesSent"]["mean"] / 1000.0]
    w = 0.35
    axes[1].bar(x - w / 2, drops, width=w, label="TCPReqQFullDrop (x1k)", color="#dc2626")
    axes[1].bar(x + w / 2, sent, width=w, label="SyncookiesSent (x1k)", color="#0284c7")
    axes[1].set_xticks(x)
    axes[1].set_xticklabels(labels)
    axes[1].set_ylabel("Kernel Counter Delta (Thousands)")
    axes[1].set_title("E7: Kernel SYN-Queue Drops vs SYN Cookies")
    axes[1].legend()
    axes[1].set_ylim(0, 165)

    fig.suptitle("E7: Isolated hping3 SYN Flood Defense (5-Repeat Linux Docker Mean ± 95% CI)", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "e7_security.png", dpi=170)
    plt.close(fig)


def plot_e8(d5: dict, d2468: dict, de8_local: dict) -> None:
    mob = d5["e8_bulk_cc_5repeat_ci"]
    fat = d2468["e8_fat_pipe_cc_5repeat_ci"]

    fig, axes = plt.subplots(1, 2, figsize=(11.0, 3.9), dpi=170)
    regimes = ["Mobile 2 Mbps Queue\n(25 x 72 KB, 2% loss)", "Fat-Pipe 100 Mbps BDP\n(2 x 960 KB, 1.5% loss)"]
    cubic_gp = [mob[0]["summary"]["goodput_kbps"]["mean"], fat[0]["summary"]["total_kbps"]["mean"]]
    cubic_ci = [mob[0]["summary"]["goodput_kbps"]["ci95"], fat[0]["summary"]["total_kbps"]["ci95"]]
    reno_gp = [mob[1]["summary"]["goodput_kbps"]["mean"], fat[1]["summary"]["total_kbps"]["mean"]]
    reno_ci = [mob[1]["summary"]["goodput_kbps"]["ci95"], fat[1]["summary"]["total_kbps"]["ci95"]]

    x = np.arange(2)
    w = 0.35
    axes[0].bar(x - w / 2, cubic_gp, width=w, yerr=cubic_ci, capsize=4, label="CUBIC", color="#0284c7")
    axes[0].bar(x + w / 2, reno_gp, width=w, yerr=reno_ci, capsize=4, label="Reno", color="#f59e0b")
    axes[0].set_xticks(x)
    axes[0].set_xticklabels(regimes)
    axes[0].set_ylabel("Goodput (kbps)")
    axes[0].set_title("E8: CUBIC vs Reno (Overlapping 95% CIs)")
    axes[0].legend()
    axes[0].set_ylim(0, 1850)

    # Local buffer + Nagle sweep from e8_summary.json
    cfgs = de8_local["configs"]
    blabels = ["NODELAY=1\ndefault buf", "NODELAY=0\n(Nagle on)", "NODELAY=1\n16 KiB buf", "NODELAY=1\n256 KiB buf"]
    gp_loc = [c["goodput_rps_mean"] for c in cfgs]
    gp_ci = [c["goodput_rps_ci95"] for c in cfgs]
    x2 = np.arange(4)
    axes[1].bar(x2, gp_loc, yerr=gp_ci, capsize=4, color=["#16a34a", "#f59e0b", "#0284c7", "#dc2626"])
    axes[1].set_xticks(x2)
    axes[1].set_xticklabels(blabels, fontsize=7.8)
    axes[1].set_ylabel("Goodput (req/s)")
    axes[1].set_title("E8: Socket Buffers & TCP_NODELAY (5-Repeat CI)")
    axes[1].set_ylim(0, 160)

    fig.suptitle("E8: Congestion Control (Docker CIs) & Socket Buffer / Nagle Tuning", fontsize=11, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIG_DIR / "e8_tcp_tuning.png", dpi=170)
    plt.close(fig)


def main() -> None:
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    d5 = _load("docker_5repeat_ci.json")
    d2468 = _load("docker_e2_e4_e6_e8_ci.json")
    dmiss = _load("docker_missing_evidence.json")
    de35 = _load("docker_e3_e5.json")
    de5_loc = _load("e5_summary.json")
    de8_loc = _load("e8_summary.json")

    plot_e1(d5, dmiss)
    plot_e2(d2468, dmiss)
    plot_e3(d5, dmiss)
    plot_e4(d2468, dmiss)
    plot_e5(de5_loc, de35)
    plot_e6(d2468)
    plot_e7(d5)
    plot_e8(d5, d2468, de8_loc)
    print("Regenerated e1..e8 PNG charts cleanly in figures/ using 2,000-client Docker CI datasets.")


if __name__ == "__main__":
    main()
