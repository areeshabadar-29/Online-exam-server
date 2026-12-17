"""Result processing, 95% Student-t CI, Jain's fairness index, and publication plots (Task B7)."""

from __future__ import annotations

import csv
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

# Exact two-sided 95% t-distribution critical values t_{0.975, df} for df = 1..30
_T_CRIT_975: dict[int, float] = {
    1: 12.7062, 2: 4.3027, 3: 3.1824, 4: 2.7764, 5: 2.5706,
    6: 2.4469, 7: 2.3646, 8: 2.3060, 9: 2.2622, 10: 2.2281,
    11: 2.2010, 12: 2.1788, 13: 2.1604, 14: 2.1448, 15: 2.1314,
    16: 2.1199, 17: 2.1098, 18: 2.1009, 19: 2.0930, 20: 2.0860,
    21: 2.0796, 22: 2.0739, 23: 2.0687, 24: 2.0639, 25: 2.0595,
    26: 2.0555, 27: 2.0518, 28: 2.0484, 29: 2.0452, 30: 2.0423,
}


def t_critical_95(df: int) -> float:
    """Return two-sided 95% Student-t critical value (uses scipy when present, else exact table)."""
    if df <= 0:
        return 0.0
    try:
        from scipy import stats  # type: ignore

        return float(stats.t.ppf(0.975, df=df))
    except Exception:
        if df in _T_CRIT_975:
            return _T_CRIT_975[df]
        # Accurate expansion for df > 30 around z_{0.975} = 1.959964
        z = 1.959963984540054
        return z + (z**3 + z) / (4.0 * df)


def percentile(values: list[float], pct: float) -> float:
    """Compute linear-interpolated percentile over a list of floats."""
    if not values:
        return 0.0
    s = sorted(values)
    idx = (len(s) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return float(s[lo])
    return float(s[lo] + (s[hi] - s[lo]) * (idx - lo))


def mean_ci95(values: list[float]) -> tuple[float, float, float, float]:
    """Return (mean, ci95_half_width, ci_low, ci_high) using Student's t-distribution."""
    n = len(values)
    if n == 0:
        return 0.0, 0.0, 0.0, 0.0
    mean = sum(values) / n
    if n == 1:
        return mean, 0.0, mean, mean
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    se = math.sqrt(var / n)
    half = t_critical_95(n - 1) * se
    return mean, half, mean - half, mean + half


def jains_fairness_index(values: list[float]) -> float:
    """Compute Jain's fairness index J = (sum x_i)^2 / (n * sum x_i^2)."""
    n = len(values)
    if n == 0:
        return 1.0
    s = sum(values)
    sq = sum(v * v for v in values)
    if sq <= 0.0:
        return 1.0
    return (s * s) / (n * sq)


def load_csv_rows(csv_path: Path) -> list[dict[str, str]]:
    with Path(csv_path).open("r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def summarize_csv(csv_path: Path) -> dict[str, Any]:
    """Compute latency percentiles, error rate, goodput, setup times, and Jain's index from CSV."""
    rows = load_csv_rows(csv_path)
    app_lats: list[float] = []
    connect_lats: list[float] = []
    group_lats: dict[str, list[float]] = defaultdict(list)
    client_ok: dict[str, int] = defaultdict(int)
    client_group_map: dict[str, str] = {}
    group_clients: dict[str, set[str]] = defaultdict(set)
    group_ok: dict[str, int] = defaultdict(int)
    timestamps: list[float] = []
    ok_app = 0
    err_app = 0
    ok_conn = 0
    err_conn = 0

    for row in rows:
        req_type = row.get("request_type", "")
        grp = row.get("group", "unknown")
        cid = row.get("client_id", "unknown")
        lat = float(row.get("latency_ms", "0") or 0.0)
        ts = float(row.get("timestamp", "0") or 0.0)
        is_ok = row.get("result", "") == "ok"
        if ts > 0:
            timestamps.append(ts)

        if req_type == "CONNECT":
            connect_lats.append(lat)
            if is_ok:
                ok_conn += 1
            else:
                err_conn += 1
            continue

        app_lats.append(lat)
        client_group_map[cid] = grp
        group_clients[grp].add(cid)
        if is_ok:
            ok_app += 1
            group_lats[grp].append(lat)
            client_ok[cid] += 1
            group_ok[grp] += 1
        else:
            err_app += 1

    duration_s = max(0.001, (max(timestamps) - min(timestamps))) if len(timestamps) >= 2 else 1.0
    total_app = ok_app + err_app
    error_rate = (err_app / total_app) if total_app > 0 else 0.0
    goodput_rps = ok_app / duration_s

    per_group: dict[str, dict[str, float]] = {}
    group_goodputs: list[float] = []
    per_student_group_goodputs: list[float] = []
    jains_within_group: dict[str, float] = {}
    for grp, lats in sorted(group_lats.items()):
        grp_gp = group_ok[grp] / duration_s
        n_grp_clients = max(1, len(group_clients.get(grp, set())))
        group_goodputs.append(grp_gp)
        per_student_group_goodputs.append(grp_gp / n_grp_clients)
        within_vals = [
            client_ok[c] / duration_s for c in group_clients.get(grp, set()) if client_ok.get(c, 0) > 0
        ]
        jains_within_group[grp] = round(jains_fairness_index(within_vals), 5)
        per_group[grp] = {
            "count": float(len(lats)),
            "clients": float(n_grp_clients),
            "mean_ms": round(sum(lats) / len(lats), 3) if lats else 0.0,
            "p50_ms": round(percentile(lats, 50), 3),
            "p95_ms": round(percentile(lats, 95), 3),
            "p99_ms": round(percentile(lats, 99), 3),
            "goodput_rps": round(grp_gp, 3),
            "per_client_goodput_rps": round(grp_gp / n_grp_clients, 3),
            "jains_fairness": jains_within_group[grp],
        }

    client_goodputs = [cnt / duration_s for cnt in client_ok.values()]
    return {
        "total_requests": total_app,
        "ok_requests": ok_app,
        "error_requests": err_app,
        "error_rate": round(error_rate, 6),
        "duration_s": round(duration_s, 4),
        "goodput_rps": round(goodput_rps, 3),
        "latency_mean_ms": round(sum(app_lats) / len(app_lats), 3) if app_lats else 0.0,
        "latency_p50_ms": round(percentile(app_lats, 50), 3),
        "latency_p95_ms": round(percentile(app_lats, 95), 3),
        "latency_p99_ms": round(percentile(app_lats, 99), 3),
        "connect_ok": ok_conn,
        "connect_err": err_conn,
        "setup_mean_ms": round(sum(connect_lats) / len(connect_lats), 3) if connect_lats else 0.0,
        "setup_p95_ms": round(percentile(connect_lats, 95), 3),
        "setup_p99_ms": round(percentile(connect_lats, 99), 3),
        "jains_clients": round(jains_fairness_index(client_goodputs), 5),
        "jains_groups": round(jains_fairness_index(group_goodputs), 5),
        "jains_per_student_across_groups": round(jains_fairness_index(per_student_group_goodputs), 5),
        "jains_within_group": jains_within_group,
        "per_group": per_group,
    }


def aggregate_repeats(
    runs: list[dict[str, Any]],
    *,
    numeric_keys: list[str] | None = None,
) -> dict[str, Any]:
    """Compute mean and 95% Student-t CI across repeated runs for numeric metrics."""
    if not runs:
        return {"repeats": 0}
    keys = numeric_keys or [
        k for k, v in runs[0].items() if isinstance(v, (int, float)) and not isinstance(v, bool)
    ]
    out: dict[str, Any] = {"repeats": len(runs)}
    for k in keys:
        vals = [float(r[k]) for r in runs if k in r and isinstance(r[k], (int, float))]
        m, half, lo, hi = mean_ci95(vals)
        out[f"{k}_mean"] = round(m, 4)
        out[f"{k}_ci95"] = round(half, 4)
        out[f"{k}_ci_low"] = round(lo, 4)
        out[f"{k}_ci_high"] = round(hi, 4)
    return out


def plot_latency_cdf(
    series_map: dict[str, list[float]],
    title: str,
    xlabel: str,
    out_path: Path,
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, ax = plt.subplots(figsize=(8, 4.8))
    for label, vals in series_map.items():
        if not vals:
            continue
        arr = np.sort(np.asarray(vals, dtype=float))
        y = np.arange(1, len(arr) + 1) / len(arr)
        ax.plot(arr, y, linewidth=1.8, label=f"{label} (n={len(arr)})")
    ax.set_title(title)
    ax.set_xlabel(xlabel)
    ax.set_ylabel("Empirical CDF")
    ax.grid(True, alpha=0.3)
    ax.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return out_path


def plot_setup_histogram(
    series_map: dict[str, list[float]],
    title: str,
    out_path: Path,
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.5))
    for label, vals in series_map.items():
        if not vals:
            continue
        arr = np.asarray(vals, dtype=float)
        ax1.hist(arr, bins=20, alpha=0.45, label=label, density=True)
        s = np.sort(arr)
        y = np.arange(1, len(s) + 1) / len(s)
        ax2.plot(s, y, linewidth=1.6, label=label)
    ax1.set_title(f"{title} — Histogram")
    ax1.set_xlabel("TCP Setup Time (ms)")
    ax1.set_ylabel("Density")
    ax1.grid(True, alpha=0.3)
    ax1.legend(fontsize=8)
    ax2.set_title(f"{title} — Setup CDF")
    ax2.set_xlabel("TCP Setup Time (ms)")
    ax2.set_ylabel("CDF")
    ax2.grid(True, alpha=0.3)
    ax2.legend(fontsize=8)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return out_path


def plot_time_wait_series(
    series_by_mode: dict[str, list[tuple[float, int]]],
    bar_summary: list[dict[str, Any]],
    out_path: Path,
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.5))
    for label, pts in series_by_mode.items():
        if not pts:
            continue
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        ax1.plot(xs, ys, marker="o", markersize=3, linewidth=1.6, label=label)
    ax1.set_title("E4: TIME_WAIT Sockets Over Time")
    ax1.set_xlabel("Elapsed Time (s)")
    ax1.set_ylabel("TIME_WAIT Sockets")
    ax1.grid(True, alpha=0.3)
    ax1.legend(fontsize=8)

    labels = [r["label"] for r in bar_summary]
    means = [r["latency_mean_ms_mean"] for r in bar_summary]
    cis = [r["latency_mean_ms_ci95"] for r in bar_summary]
    x = np.arange(len(labels))
    ax2.bar(x, means, yerr=cis, capsize=4, color="#3b82f6", alpha=0.85)
    ax2.set_xticks(x)
    ax2.set_xticklabels(labels, rotation=15, ha="right", fontsize=8)
    ax2.set_title("E4: Request Latency Mean ± 95% CI")
    ax2.set_ylabel("Latency (ms)")
    ax2.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return out_path


def plot_heterogeneous_groups(
    group_stats: dict[str, dict[str, float]],
    detection_times: dict[str, float],
    out_path: Path,
) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.5))
    groups = list(group_stats.keys())
    p50s = [group_stats[g]["p50_ms"] for g in groups]
    p95s = [group_stats[g]["p95_ms"] for g in groups]
    x = np.arange(len(groups))
    w = 0.35
    ax1.bar(x - w / 2, p50s, width=w, label="p50 (ms)")
    ax1.bar(x + w / 2, p95s, width=w, label="p95 (ms)")
    ax1.set_xticks(x)
    ax1.set_xticklabels(groups)
    ax1.set_title("E6: Per-Group Latency (Mixed Campus/Hostel/Mobile)")
    ax1.set_ylabel("Latency (ms)")
    ax1.grid(True, axis="y", alpha=0.3)
    ax1.legend()

    d_labels = list(detection_times.keys())
    d_vals = [detection_times[k] for k in d_labels]
    ax2.bar(np.arange(len(d_labels)), d_vals, color=["#10b981", "#f59e0b", "#6366f1"][: len(d_labels)])
    ax2.set_xticks(np.arange(len(d_labels)))
    ax2.set_xticklabels(d_labels, rotation=12, ha="right", fontsize=8)
    ax2.set_title("E6: Dead-Peer Detection Time")
    ax2.set_ylabel("Detection Time (s)")
    ax2.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return out_path


def plot_security_impact(rows: list[dict[str, Any]], out_path: Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.5))
    labels = [r["scenario"] for r in rows]
    succ = [r["legit_success_pct_mean"] for r in rows]
    succ_ci = [r["legit_success_pct_ci95"] for r in rows]
    p95 = [r["legit_p95_ms_mean"] for r in rows]
    p95_ci = [r["legit_p95_ms_ci95"] for r in rows]
    x = np.arange(len(labels))
    ax1.bar(x, succ, yerr=succ_ci, capsize=4, color="#10b981")
    ax1.set_ylim(0, 110)
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels, rotation=15, ha="right", fontsize=8)
    ax1.set_title("E7: Legitimate NAT-ed Client Success (%)")
    ax1.set_ylabel("Success Rate (%)")
    ax1.grid(True, axis="y", alpha=0.3)

    ax2.bar(x, p95, yerr=p95_ci, capsize=4, color="#ef4444")
    ax2.set_xticks(x)
    ax2.set_xticklabels(labels, rotation=15, ha="right", fontsize=8)
    ax2.set_title("E7: Legitimate Client p95 Latency (ms)")
    ax2.set_ylabel("Latency (ms)")
    ax2.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return out_path


def plot_tcp_tuning(rows: list[dict[str, Any]], out_path: Path) -> Path:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(11, 4.5))
    labels = [r["label"] for r in rows]
    p95 = [r["latency_p95_ms_mean"] for r in rows]
    p95_ci = [r["latency_p95_ms_ci95"] for r in rows]
    jains = [r["jains_clients_mean"] for r in rows]
    x = np.arange(len(labels))
    ax1.bar(x, p95, yerr=p95_ci, capsize=4, color="#6366f1")
    ax1.set_xticks(x)
    ax1.set_xticklabels(labels, rotation=18, ha="right", fontsize=8)
    ax1.set_title("E8: TCP Tuning p95 Latency (ms)")
    ax1.set_ylabel("p95 Latency (ms)")
    ax1.grid(True, axis="y", alpha=0.3)

    ax2.bar(x, jains, color="#14b8a6")
    ax2.set_ylim(0, 1.08)
    ax2.set_xticks(x)
    ax2.set_xticklabels(labels, rotation=18, ha="right", fontsize=8)
    ax2.set_title("E8: Jain's Fairness Index Across Clients")
    ax2.set_ylabel("Jain's Index")
    ax2.grid(True, axis="y", alpha=0.3)
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)
    return out_path
