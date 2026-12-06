#!/usr/bin/env python3
"""Generate verified LaTeX metrics/tables and vector figures from unified 10s x 5 runs."""
import csv
import json
import math
import os
import statistics
from collections import defaultdict
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

REPO = Path(__file__).resolve().parent.parent
DATA = REPO / "results" / "m4-unified-10s-r5"
PAPER = REPO / "paper"
FIG_DIR = PAPER / "figures"
FIG_DIR.mkdir(parents=True, exist_ok=True)

SUMMARY = list(csv.DictReader((DATA / "summary.csv").open(newline="")))
PHASES = list(csv.DictReader((DATA / "transition-phases.csv").open(newline="")))
ENV = json.loads((DATA / "environment.json").read_text())
CAL_SUM = list(csv.DictReader((DATA / "calibration" / "summary.csv").open(newline="")))
CAL_HEDGE = list(csv.DictReader((DATA / "calibration" / "hedge-candidates.csv").open(newline="")))

plt.rcParams.update({
    "font.family": "sans-serif",
    "font.sans-serif": ["DejaVu Sans", "Arial", "Helvetica"],
    "font.size": 7.5,
    "axes.titlesize": 8.0,
    "axes.labelsize": 7.5,
    "xtick.labelsize": 6.8,
    "ytick.labelsize": 6.8,
    "legend.fontsize": 6.4,
    "axes.linewidth": 0.6,
    "pdf.fonttype": 42,
    "ps.fonttype": 42,
})

# Okabe-Ito color-blind-safe palette
C_RR = "#7F7F7F"
C_LB = "#0072B2"
C_FIX = "#D55E00"
C_BUD2 = "#009E73"
C_BUD4 = "#E69F00"
C_PURP = "#CC79A7"

GROUPS = defaultdict(list)
for row in SUMMARY:
    key = (
        int(row["offered_reads_per_sec"]),
        row["interference"],
        row["mode"],
        int(row["delay_us"]),
        int(row["permit_limit"]),
        int(row["threshold"]),
    )
    GROUPS[key].append(row)

RUN_MAP = {r["case"]: r for r in SUMMARY}
PHASE_GROUPS = defaultdict(list)
for p in PHASES:
    r = RUN_MAP[p["case"]]
    key = (
        p["phase_at_arrival"],
        r["mode"],
        int(r["delay_us"]),
        int(r["permit_limit"]),
        int(r["threshold"]),
    )
    PHASE_GROUPS[key].append(p)


def stat(rate, interf, mode, d, P, T):
    rows = GROUPS[(rate, interf, mode, d, P, T)]
    assert rows, f"Missing group {(rate, interf, mode, d, P, T)}"
    p99 = [float(r["p99_us"]) / 1000.0 for r in rows]
    rps = [float(r["replicas_per_success"]) for r in rows]
    los = [int(r["peak_outstanding_losers"]) for r in rows]
    c99 = [float(r["cleanup_p99_us"]) / 1000.0 for r in rows if r["cleanup_p99_us"] != "nan"]
    return {
        "p99": statistics.median(p99),
        "p99_lo": min(p99),
        "p99_hi": max(p99),
        "rps": statistics.median(rps),
        "rps_lo": min(rps),
        "rps_hi": max(rps),
        "los_med": statistics.median(los),
        "los_max": max(los),
        "c99": statistics.median(c99) if c99 else 0.0,
    }


def pstat(phase, mode, d, P, T):
    rows = PHASE_GROUPS[(phase, mode, d, P, T)]
    assert rows, f"Missing phase group {(phase, mode, d, P, T)}"
    p99 = [float(r["p99_us"]) / 1000.0 for r in rows]
    rps = [float(r["replicas_per_success"]) for r in rows]
    los = [int(r["peak_outstanding_losers"]) for r in rows]
    return {
        "p99": statistics.median(p99),
        "p99_lo": min(p99),
        "p99_hi": max(p99),
        "rps": statistics.median(rps),
        "rps_lo": min(rps),
        "rps_hi": max(rps),
        "los_med": statistics.median(los),
        "los_max": max(los),
    }


def replay_case(case, P, T, delay_us):
    folder = DATA / "runs" / case
    with (folder / "run-logical.csv").open() as f:
        logical = {int(r["id"]): r for r in csv.DictReader(f)}
    with (folder / "run-replica.csv").open() as f:
        replicas = list(csv.DictReader(f))
    events = []
    req_start_disk = {}
    for rep in replicas:
        rid, att, dsk = int(rep["id"]), int(rep["attempt"]), int(rep["disk"])
        events.append((int(rep["start_ns"]), 0, "submit", (rid, att, dsk)))
        events.append((int(rep["end_ns"]), 1, "complete", (rid, att, dsk)))
        if att == 1:
            req_start_disk[rid] = dsk
            events.append((int(logical[rid]["admitted_ns"]) + delay_us * 1000, 2, "due", rid))
    events.sort(key=lambda x: (x[0], x[1]))
    outstanding = [0, 0]
    pending = defaultdict(int)
    finished = set()
    permits = 0
    has_permit = set()
    issued = denied_p = denied_t = alt_wins = 0
    for ts, _, kind, payload in events:
        if kind == "submit":
            rid, att, dsk = payload
            outstanding[dsk] += 1
            pending[rid] += 1
            if att == 2:
                issued += 1
                if P > 0:
                    permits += 1
                    has_permit.add(rid)
                if int(logical[rid]["winner"]) == dsk:
                    alt_wins += 1
        elif kind == "complete":
            rid, att, dsk = payload
            outstanding[dsk] -= 1
            pending[rid] -= 1
            if ts >= int(logical[rid]["end_ns"]):
                finished.add(rid)
            if pending[rid] == 0 and rid in has_permit:
                permits -= 1
                has_permit.remove(rid)
        elif kind == "due":
            rid = payload
            if rid in finished or int(logical[rid]["end_ns"]) <= ts:
                continue
            if int(logical[rid]["issued"]) == 2:
                continue
            alt = 1 - req_start_disk[rid]
            if P > 0 and permits >= P:
                denied_p += 1
            elif T > 0 and outstanding[alt] >= T:
                denied_t += 1
    return {
        "issued": issued,
        "denied_p": denied_p,
        "denied_t": denied_t,
        "win_pct": (100.0 * alt_wins / issued) if issued else 0.0,
    }


# ============================================================
# Fig 1: Tradeoff Overview (120 & 240 reads/s) - Non-overlapping annotations
# ============================================================
def build_fig1():
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.0, 2.35))
    lbl_map = {"none": "None", "a": "A", "b": "B", "both": "AB"}

    # Clean explicit annotation coordinates (text_x, text_y) using arrows where needed
    pos_120 = {
        ("less-busy", "none"): (0.975, 22.8),
        ("less-busy", "a"): (0.975, 32.5),
        ("less-busy", "b"): (0.975, 38.8),
        ("less-busy", "both"): (0.975, 49.0),
        ("fixed", "none"): (1.075, 13.0),
        ("fixed", "a"): (1.355, 25.0),
        ("fixed", "b"): (1.295, 18.0),
        ("fixed", "both"): (1.560, 28.5),
        ("budget", "none"): (1.020, 6.2),
        ("budget", "a"): (1.168, 28.0),
        ("budget", "b"): (1.168, 20.0),
        ("budget", "both"): (1.195, 43.2),
    }
    pos_240 = {
        ("less-busy", "none"): (0.975, 11.2),
        ("less-busy", "a"): (0.975, 37.5),
        ("less-busy", "b"): (0.975, 44.5),
        ("less-busy", "both"): (0.975, 62.5),
        ("fixed", "none"): (1.345, 20.0),
        ("fixed", "a"): (1.545, 30.8),
        ("fixed", "b"): (1.490, 21.8),
        ("fixed", "both"): (1.565, 43.5),
        ("budget", "none"): (1.055, 45.2),
        ("budget", "a"): (1.125, 37.2),
        ("budget", "b"): (1.125, 28.0),
        ("budget", "both"): (1.080, 59.0),
    }

    for ax, rate, title, pmap in [
        (ax1, 120, "120 reads/s (Light Load)", pos_120),
        (ax2, 240, "240 reads/s (Moderate Load)", pos_240),
    ]:
        for mode, P, T, label, col, mk in [
            ("less-busy", 0, 0, "Less-Busy", C_LB, "o"),
            ("fixed", 0, 0, r"Fixed-Delay ($\Delta=p_{90}$)", C_FIX, "^"),
            ("budget", 2, 1, r"Budget ($P=2, T=1$)", C_BUD2, "s"),
        ]:
            xs, ys = [], []
            for interf in ("none", "a", "b", "both"):
                m = stat(rate, interf, mode, 9566 if mode != "less-busy" else 0, P, T)
                xv, yv = m["rps"], m["p99"]
                xs.append(xv)
                ys.append(yv)
                tx, ty = pmap[(mode, interf)]
                ax.annotate(
                    lbl_map[interf],
                    xy=(xv, yv),
                    xytext=(tx, ty),
                    fontsize=6.2,
                    color="#222222",
                    ha="center",
                    va="center",
                    arrowprops=dict(arrowstyle="-", lw=0.45, color="#777777", shrinkA=1, shrinkB=2.5),
                )
            ax.scatter(xs, ys, color=col, marker=mk, s=34, label=label,
                       edgecolor="black", linewidth=0.45, zorder=3)
        ax.set_title(title, fontsize=8.0, pad=4)
        ax.set_xlabel("Replica Reads per Success")
        ax.set_xlim(0.93, 1.69)
        ax.grid(True, linestyle=":", alpha=0.4, linewidth=0.5)

    ax1.set_ylabel("Median p99 Latency (ms)")
    ax1.set_ylim(4, 54)
    ax2.set_ylim(6, 68)
    ax1.legend(loc="upper right", frameon=True, framealpha=0.95, fontsize=6.4)
    fig.tight_layout(pad=0.35)
    fig.savefig(FIG_DIR / "fig1_tradeoff.pdf")
    plt.close(fig)


# ============================================================
# Fig 2: Permit-Until-Drain Lifecycle for Request 25 (rate120-a-r0-budget-9566-2-1)
# ============================================================
def build_fig2():
    fig, ax = plt.subplots(figsize=(3.45, 2.25))
    # Request 25 from rate120-a-r0-budget-9566-2-1:
    # adm=208.452, primary=208.459->231.483 (disk 0), due=218.018 (req 26 on disk 1: 216.788->220.709),
    # hedge=220.721->223.690 (disk 1 wins), drain=231.483 (7.794 ms cleanup gap)
    ax.barh(2.3, 231.483 - 208.459, left=208.459, height=0.32, color=C_LB, alpha=0.88, edgecolor="black", linewidth=0.5)
    ax.barh(1.3, 223.690 - 220.721, left=220.721, height=0.32, color=C_BUD2, alpha=0.88, edgecolor="black", linewidth=0.5)
    ax.barh(0.35, 231.483 - 220.721, left=220.721, height=0.32, color=C_BUD4, alpha=0.88, edgecolor="black", linewidth=0.5)

    # Delta bracket above primary
    ax.plot([208.452, 218.018], [2.82, 2.82], color="#444444", linewidth=0.9)
    ax.plot([208.452, 208.452], [2.72, 2.92], color="#444444", linewidth=0.9)
    ax.plot([218.018, 218.018], [2.72, 2.92], color="#444444", linewidth=0.9)
    ax.text(213.235, 2.95, r"$\Delta = 9.566$ ms", fontsize=6.0, ha="center", va="bottom", color="#222222")

    ax.axvline(218.018, color="#777777", linestyle=":", linewidth=0.8)
    ax.axvline(223.690, color="#222222", linestyle="--", linewidth=0.8)
    ax.axvline(231.483, color="#222222", linestyle="--", linewidth=0.8)
    ax.axvspan(223.690, 231.483, color=C_FIX, alpha=0.14)

    ax.text(208.459, 2.52, "208.459: Primary A", fontsize=5.8, ha="left", va="bottom")
    ax.text(217.5, 1.72, r"218.018: $\Delta$ due" + "\n" + r"(blocked: $alt=1$)", fontsize=5.6, ha="right", va="center", color="#444444")
    ax.text(220.2, 1.25, "220.721: Hedge B\n($P<2, alt<1$)", fontsize=5.6, ha="right", va="center", color="#005A40")
    ax.annotate("223.690: B wins\n(logical end)", xy=(223.690, 1.14), xytext=(227.6, 0.90),
                fontsize=5.6, ha="center", va="top", color="#00664B", fontweight="bold",
                arrowprops=dict(arrowstyle="->", lw=0.6, color="#00664B"))
    ax.text(231.8, 2.3, "231.483:\nA drains\n(permit freed)", fontsize=5.6, ha="left", va="center", color="#A04000", fontweight="bold")
    ax.annotate("7.794 ms gap\n(permit held)", xy=(227.5, 0.35), xytext=(219.8, 0.35),
                fontsize=5.6, ha="right", va="center", color="#222222",
                arrowprops=dict(arrowstyle="->", lw=0.6, color="#444444"))

    ax.set_yticks([0.35, 1.3, 2.3])
    ax.set_yticklabels(["Permit", "Drive B\n(Hedge)", "Drive A\n(Primary)"])
    ax.set_xlim(207.2, 237.8)
    ax.set_ylim(-0.05, 3.32)
    ax.set_xlabel("Elapsed Run Time (ms)")
    ax.grid(True, axis="x", linestyle=":", alpha=0.4, linewidth=0.5)
    fig.tight_layout(pad=0.3)
    fig.savefig(FIG_DIR / "fig2_lifecycle.pdf")
    plt.close(fig)


# ============================================================
# Fig 3: Normalized Bars Across All 8 Steady Conditions (10s x 5)
# ============================================================
def build_fig3():
    conds = [
        (120, "none", "120\nNone"),
        (120, "a", "120\nA"),
        (120, "b", "120\nB"),
        (120, "both", "120\nAB"),
        (240, "none", "240\nNone"),
        (240, "a", "240\nA"),
        (240, "b", "240\nB"),
        (240, "both", "240\nAB"),
    ]
    policies = [
        ("Round-Robin", "round-robin", 0, 0, 0, C_RR),
        ("Less-Busy", "less-busy", 0, 0, 0, C_LB),
        (r"Fixed-Delay ($p_{90}$)", "fixed", 9566, 0, 0, C_FIX),
        ("Budget ($P=2, T=1$)", "budget", 9566, 2, 1, C_BUD2),
    ]
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.0, 2.4))
    x = np.arange(len(conds))
    w = 0.2
    cap_hi = 4.35

    for i, (pname, mode, d, P, T, col) in enumerate(policies):
        mp99, ep_lo, ep_hi = [], [], []
        mrps, er_lo, er_hi = [], [], []
        outlier_notes = []
        for idx, (rate, interf, _) in enumerate(conds):
            base = stat(rate, interf, "less-busy", 0, 0, 0)["p99"]
            rows = GROUPS[(rate, interf, mode, d, P, T)]
            np99 = [float(r["p99_us"]) / 1000.0 / base for r in rows]
            nrps = [float(r["replicas_per_success"]) for r in rows]
            med_p = statistics.median(np99)
            med_r = statistics.median(nrps)
            mp99.append(med_p)
            ep_lo.append(med_p - min(np99))
            raw_hi = max(np99)
            if raw_hi > 4.6:  # Cap huge repeat-0 spike on 120-None RR visually with callout
                ep_hi.append(max(0.0, cap_hi - med_p))
                outlier_notes.append((idx + (i - 1.5) * w, raw_hi))
            else:
                ep_hi.append(raw_hi - med_p)
            mrps.append(med_r)
            er_lo.append(med_r - min(nrps))
            er_hi.append(max(nrps) - med_r)

        ax1.bar(x + (i - 1.5) * w, mp99, width=w, yerr=[ep_lo, ep_hi],
                error_kw=dict(lw=0.6, capsize=1.5), label=pname, color=col, edgecolor="black", linewidth=0.35)
        ax2.bar(x + (i - 1.5) * w, mrps, width=w, yerr=[er_lo, er_hi],
                error_kw=dict(lw=0.6, capsize=1.5), label=pname, color=col, edgecolor="black", linewidth=0.35)
        for ox, oval in outlier_notes:
            ax1.text(ox + 0.08, cap_hi + 0.10, f"r0:{oval:.1f}x*", fontsize=5.6, ha="left", va="bottom", color="#444444")

    ax1.axhline(1.0, color="#333333", linestyle="--", linewidth=0.7)
    ax1.set_xticks(x)
    ax1.set_xticklabels([c[2] for c in conds])
    ax1.set_ylabel("Normalized p99 Latency\n(vs. Less-Busy = 1.0)")
    ax1.set_ylim(0, 5.10)
    ax1.grid(True, axis="y", linestyle=":", alpha=0.4, linewidth=0.5)
    ax1.legend(loc="upper right", ncol=2, frameon=True, fontsize=6.0)

    ax2.axhline(1.0, color="#333333", linestyle="--", linewidth=0.7)
    ax2.set_xticks(x)
    ax2.set_xticklabels([c[2] for c in conds])
    ax2.set_ylabel("Replica Reads per Success")
    ax2.set_ylim(0.90, 1.72)
    ax2.grid(True, axis="y", linestyle=":", alpha=0.4, linewidth=0.5)

    fig.tight_layout(pad=0.35)
    fig.savefig(FIG_DIR / "fig3_normalized_bars.pdf")
    plt.close(fig)


# ============================================================
# Fig 4: Mechanistic Hedge Breakdown (120-A and 240-AB, 10s x 5)
# ============================================================
def build_fig4():
    cfgs = [
        ("P=1", "budget", 1, 1),
        ("P=2", "budget", 2, 1),
        ("P=4", "budget", 4, 1),
        ("Fix", "fixed", 0, 0),
    ]
    data_bd = {}
    for cond_key, rate, interf in [("120-A", 120, "a"), ("240-AB", 240, "both")]:
        for lbl, mode, P, T in cfgs:
            rows = GROUPS[(rate, interf, mode, 9566, P, T)]
            reps = [replay_case(r["case"], P, T, 9566) for r in rows]
            data_bd[(cond_key, lbl)] = {
                "issued": statistics.median(x["issued"] for x in reps),
                "denied_p": statistics.median(x["denied_p"] for x in reps),
                "denied_t": statistics.median(x["denied_t"] for x in reps),
                "win_rate_pct": statistics.median(x["win_pct"] for x in reps),
                "peak_losers": max(int(r["peak_outstanding_losers"]) for r in rows),
            }

    fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(7.0, 2.15))
    labels, iss, dp, dt, win, los = [], [], [], [], [], []
    for cond_key in ("120-A", "240-AB"):
        for lbl, _, _, _ in cfgs:
            d = data_bd[(cond_key, lbl)]
            labels.append(lbl)
            iss.append(d["issued"])
            dp.append(d["denied_p"])
            dt.append(d["denied_t"])
            win.append(d["win_rate_pct"])
            los.append(d["peak_losers"])

    xi = np.arange(len(labels))
    w = 0.62
    ax1.bar(xi, iss, width=w, color=C_BUD2, edgecolor="black", linewidth=0.4, label="Issued")
    ax1.bar(xi, dp, bottom=iss, width=w, color=C_BUD4, edgecolor="black", linewidth=0.4, label="Denied (P)")
    bot2 = [a + b for a, b in zip(iss, dp)]
    ax1.bar(xi, dt, bottom=bot2, width=w, color=C_LB, edgecolor="black", linewidth=0.4, label="Denied (T)")
    ax1.set_ylabel("Eligible Slow Requests")
    ax1.set_ylim(0, 1750)
    ax1.legend(loc="upper left", frameon=True, fontsize=6.0)

    ax2.bar(xi, win, width=w, color=[C_BUD2]*3 + [C_FIX] + [C_BUD2]*3 + [C_FIX], edgecolor="black", linewidth=0.4)
    ax2.set_ylabel("Hedge Win Rate (%)")
    ax2.set_ylim(0, 68)

    ax3.bar(xi, los, width=w, color=[C_BUD2]*3 + [C_FIX] + [C_BUD2]*3 + [C_FIX], edgecolor="black", linewidth=0.4)
    ax3.set_ylabel("Max Peak Unfinished Losers")
    ax3.set_ylim(0, 10.5)

    for ax in (ax1, ax2, ax3):
        ax.axvline(3.5, color="#555555", linestyle="--", linewidth=0.8)
        ax.set_xticks(xi)
        ax.set_xticklabels(labels, fontsize=6.2)
        ax.grid(True, axis="y", linestyle=":", alpha=0.4, linewidth=0.5)
        ax.text(1.5, -0.17, "120-A", transform=ax.get_xaxis_transform(), ha="center", va="top", fontsize=7.0, fontweight="bold")
        ax.text(5.5, -0.17, "240-AB", transform=ax.get_xaxis_transform(), ha="center", va="top", fontsize=7.0, fontweight="bold")

    fig.tight_layout(pad=0.35)
    fig.savefig(FIG_DIR / "fig4_hedge_breakdown.pdf")
    plt.close(fig)
    return data_bd


# ============================================================
# Fig 5: Transition Time Series (10s x 5, 1.0s bins across 0..10s, transition at 5.0s)
# ============================================================
def build_fig5():
    bins = np.arange(0.0, 10.0, 1.0)
    centers = bins + 0.5
    series = [
        ("Less-Busy", "less-busy", 0, 0, 0, C_LB, "-"),
        (r"Budget ($P=2, T=1$)", "budget", 9566, 2, 1, C_BUD2, "-"),
        (r"Budget ($P=4, T=4$)", "budget", 9566, 4, 4, C_PURP, "-."),
        (r"Budget ($P=2, T=0$)", "budget", 9566, 2, 0, C_BUD4, "--"),
        (r"Fixed-Delay ($p_{90}$)", "fixed", 9566, 0, 0, C_FIX, ":"),
    ]
    fig, ax = plt.subplots(figsize=(3.45, 2.2))
    for lbl, mode, d, P, T, col, ls in series:
        rows = GROUPS[(240, "transition", mode, d, P, T)]
        bin_mat = [[] for _ in bins]
        for r in rows:
            with (DATA / "runs" / r["case"] / "run-logical.csv").open() as f:
                logical = list(csv.DictReader(f))
            for bi, bstart in enumerate(bins):
                lats = sorted(
                    (int(lr["end_ns"]) - int(lr["start_ns"])) / 1e6
                    for lr in logical
                    if bstart <= int(lr["start_ns"]) / 1e9 < bstart + 1.0
                )
                bin_mat[bi].append(lats[math.ceil(0.95 * len(lats)) - 1])
        meds = [statistics.median(b) for b in bin_mat]
        los = [min(b) for b in bin_mat]
        his = [max(b) for b in bin_mat]
        ax.plot(centers, meds, color=col, linestyle=ls, linewidth=1.45, marker="o", markersize=2.6, label=lbl)
        ax.fill_between(centers, los, his, color=col, alpha=0.11)

    ax.axvline(5.0, color="#222222", linestyle="-.", linewidth=0.9)
    ax.axvspan(0, 5.0, color="#F2F2F2", alpha=0.5, zorder=0)
    ax.text(2.5, 53.5, "Phase 1: A only", fontsize=6.4, ha="center", color="#333333", fontweight="bold")
    ax.text(7.5, 53.5, "Phase 2: Both A & B", fontsize=6.4, ha="center", color="#8B0000", fontweight="bold")
    ax.set_xlabel("Scheduled Arrival Time (s)")
    ax.set_ylabel("1 s Window p95 Latency (ms)")
    ax.set_xlim(0.0, 10.0)
    ax.set_ylim(0, 57.5)
    ax.grid(True, linestyle=":", alpha=0.4, linewidth=0.5)
    ax.legend(loc="upper left", bbox_to_anchor=(0.01, 0.90), frameon=True, framealpha=0.95, fontsize=5.7)
    fig.tight_layout(pad=0.3)
    fig.savefig(FIG_DIR / "fig5_transition_timeseries.pdf")
    plt.close(fig)


# ============================================================
# Fig 6: Fair Equal-Cost Pareto Frontiers (Fixed Delta Sweep vs Budget P x T & Delta)
# ============================================================
def build_fig6():
    panels = [
        (120, "a", "120 reads/s, Drive A"),
        (120, "both", "120 reads/s, Both Drives"),
        (240, "a", "240 reads/s, Drive A"),
        (240, "both", "240 reads/s, Both Drives"),
    ]
    fixed_delays = [8007, 9566, 10207, 12500, 16000, 22000]
    dlbls = {8007: r"$p_{75}$", 9566: r"$p_{90}$", 10207: r"$p_{95}$", 12500: "12.5", 16000: "16", 22000: "22"}

    fig, axes = plt.subplots(2, 2, figsize=(7.0, 3.15))
    for ax, (rate, interf, title) in zip(axes.flat, panels):
        # Less-busy horizontal dashed line + point
        lb = stat(rate, interf, "less-busy", 0, 0, 0)
        ax.axhline(lb["p99"], color=C_LB, linestyle="--", linewidth=0.9, alpha=0.75, label="Less-Busy baseline")
        ax.scatter([lb["rps"]], [lb["p99"]], color=C_LB, marker="o", s=34, edgecolor="black", linewidth=0.5, zorder=5)

        # Fixed-delay Delta sweep curve
        fxs, fys = [], []
        lbl_offs = {
            8007: (-4, -10),
            9566: (6, 6) if interf == "a" else (0, -10),
            12500: (-10, -10) if rate == 120 and interf == "a" else (0, -10),
            16000: (0, 6) if interf == "a" else (0, -10),
            22000: (6, 4) if rate == 120 and interf == "a" else (0, -10),
        }
        for d in fixed_delays:
            m = stat(rate, interf, "fixed", d, 0, 0)
            fxs.append(m["rps"])
            fys.append(m["p99"])
            if d in lbl_offs:
                ox, oy = lbl_offs[d]
                ax.annotate(dlbls[d], (m["rps"], m["p99"]), xytext=(ox, oy),
                            textcoords="offset points", ha="center", va="center",
                            fontsize=5.5, color="#8A3000")
        ax.plot(fxs, fys, color=C_FIX, marker="^", markersize=5.2, linewidth=1.4,
                markeredgecolor="black", markeredgewidth=0.4, label=r"Fixed-Delay ($\Delta$ sweep)", zorder=4)

        # Budget P=2, T=1 across Delta
        b21x = [stat(rate, interf, "budget", d, 2, 1)["rps"] for d in (8007, 9566, 10207, 12500)]
        b21y = [stat(rate, interf, "budget", d, 2, 1)["p99"] for d in (8007, 9566, 10207, 12500)]
        ax.plot(b21x, b21y, color=C_BUD2, marker="s", markersize=4.6, linewidth=1.1, linestyle="-",
                markeredgecolor="black", markeredgewidth=0.4, label=r"Budget ($P=2, T=1$; $\Delta$ sweep)", zorder=4)

        # Budget P=4, T=4 across Delta
        b44x = [stat(rate, interf, "budget", d, 4, 4)["rps"] for d in (8007, 9566, 10207, 12500)]
        b44y = [stat(rate, interf, "budget", d, 4, 4)["p99"] for d in (8007, 9566, 10207, 12500)]
        ax.plot(b44x, b44y, color=C_PURP, marker="D", markersize=4.2, linewidth=1.1, linestyle="-.",
                markeredgecolor="black", markeredgewidth=0.4, label=r"Budget ($P=4, T=4$; $\Delta$ sweep)", zorder=4)

        # Highlight other Budget (P, T) points at p90
        other_x, other_y = [], []
        for P in (1, 2, 4):
            for T in (1, 2, 4, 0):
                if (P, T) in ((2, 1), (4, 4)):
                    continue
                m = stat(rate, interf, "budget", 9566, P, T)
                other_x.append(m["rps"])
                other_y.append(m["p99"])
        ax.scatter(other_x, other_y, color=C_BUD4, marker="o", s=20, alpha=0.85,
                   edgecolor="black", linewidth=0.35, label=r"Other Budget $(P,T)$ at $p_{90}$", zorder=3)

        all_y = fys + b21y + b44y + other_y + [lb["p99"]]
        y_lo, y_hi = min(all_y), max(all_y)
        span = y_hi - y_lo
        ax.set_ylim(y_lo - 0.21 * span, y_hi + 0.09 * span)
        ax.set_title(title, fontsize=7.8, pad=3)
        ax.grid(True, linestyle=":", alpha=0.4, linewidth=0.5)
        ax.set_xlim(0.96, 1.76)

    axes[1, 0].set_xlabel("Replica Reads per Success")
    axes[1, 1].set_xlabel("Replica Reads per Success")
    fig.supylabel("Median p99 Latency (ms)", fontsize=7.5, x=0.015)
    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=3, frameon=True, fontsize=6.0, bbox_to_anchor=(0.52, 0.005))
    fig.tight_layout(rect=(0.025, 0.11, 1, 1), pad=0.35)
    fig.savefig(FIG_DIR / "fig6_pareto_delta.pdf")
    plt.close(fig)


# ============================================================
# Fig 7: Full P x T Interaction Heatmap (240-Both) + Early-Release Frontier (240-Both & Transition)
# ============================================================
def build_fig7():
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.0, 2.10), gridspec_kw={"width_ratios": [1.05, 1.15]})

    # Left: P x T Heatmap on 240-Both (10s x 5)
    Ts = [1, 2, 4, 0]
    Ps = [1, 2, 4]
    grid = np.zeros((len(Ts), len(Ps)))
    ann = [[""] * len(Ps) for _ in Ts]
    for ti, T in enumerate(Ts):
        for pi, P in enumerate(Ps):
            m = stat(240, "both", "budget", 9566, P, T)
            grid[ti, pi] = m["p99"]
            ann[ti][pi] = f"{m['p99']:.1f} ms\n({m['rps']:.2f}x, L={m['los_max']})"
    im = ax1.imshow(grid, cmap="YlGnBu_r", aspect="auto", vmin=39, vmax=61)
    for ti in range(len(Ts)):
        for pi in range(len(Ps)):
            col = "white" if grid[ti, pi] < 48.0 else "black"
            ax1.text(pi, ti, ann[ti][pi], ha="center", va="center", color=col, fontsize=6.0, fontweight="bold")
    ax1.set_xticks(range(len(Ps)))
    ax1.set_xticklabels([f"P = {p}" for p in Ps])
    ax1.set_yticks(range(len(Ts)))
    ax1.set_yticklabels(["T = 1 (On)", "T = 2", "T = 4", "T = 0 (Off)"])
    ax1.set_title(r"$P \times T$ Grid on 240-Both ($\Delta=p_{90}$, 10s$\times$5)", fontsize=7.8, pad=4)
    cbar = fig.colorbar(im, ax=ax1, fraction=0.05, pad=0.03)
    cbar.set_label("Median p99 (ms)", fontsize=6.5)

    # Right: Permit-Until-Drain vs Early-Release on 240-Both (p99 vs Replicas + Max Loser annotations)
    off_map = {
        ("budget", 1): (14, 10),
        ("budget", 2): (-30, -16),
        ("budget", 4): (12, 14),
        ("budget-early", 1): (14, 10),
        ("budget-early", 2): (-26, -15),
        ("budget-early", 4): (10, 12),
    }
    for mode, label, col, mk, ls in [
        ("budget", "Permit-Until-Drain", C_BUD2, "s", "-"),
        ("budget-early", "Early Release", C_FIX, "o", "--"),
    ]:
        # T=0 sequence P=1,2,4
        xs0 = [stat(240, "both", mode, 9566, p, 0)["rps"] for p in (1, 2, 4)]
        ys0 = [stat(240, "both", mode, 9566, p, 0)["p99"] for p in (1, 2, 4)]
        ls0 = [stat(240, "both", mode, 9566, p, 0)["los_max"] for p in (1, 2, 4)]
        ax2.plot(xs0, ys0, color=col, marker=mk, linestyle=ls, linewidth=1.4, markersize=5.0,
                 markeredgecolor="black", markeredgewidth=0.45, label=f"{label} ($T=0$)")
        for idx, p in enumerate((1, 2, 4)):
            ox, oy = off_map[(mode, p)]
            ax2.annotate(f"P={p}, L={ls0[idx]}", (xs0[idx], ys0[idx]), xytext=(ox, oy),
                         textcoords="offset points", ha="center", va="center", fontsize=5.5, color="#222222",
                         arrowprops=dict(arrowstyle="-", lw=0.45, color="#666666", shrinkA=1, shrinkB=2.5))

        # T=1 cluster P=1,2,4
        xs1 = [stat(240, "both", mode, 9566, p, 1)["rps"] for p in (1, 2, 4)]
        ys1 = [stat(240, "both", mode, 9566, p, 1)["p99"] for p in (1, 2, 4)]
        ax2.scatter(xs1, ys1, color=col, marker=mk, s=26, alpha=0.65, edgecolor="black", linewidth=0.35)

    fx = stat(240, "both", "fixed", 9566, 0, 0)
    ax2.scatter([fx["rps"]], [fx["p99"]], color=C_LB, marker="^", s=45, edgecolor="black",
                linewidth=0.5, zorder=5, label=rf"Fixed $p_{{90}}$ (L={fx['los_max']})")
    ax2.text(1.075, 56.8, r"$T=1$ cluster" + "\n(L=1–2)", fontsize=5.7, color="#444444")
    ax2.set_xlabel("Replica Reads per Success")
    ax2.set_ylabel("Median p99 Latency (ms)")
    ax2.set_xlim(1.00, 1.69)
    ax2.set_ylim(34.0, 64.0)
    ax2.set_title(r"Drain vs. Early Release (240-Both, 10s$\times$5)", fontsize=7.8, pad=4)
    ax2.grid(True, linestyle=":", alpha=0.4, linewidth=0.5)
    ax2.legend(loc="upper right", frameon=True, fontsize=5.8)

    fig.tight_layout(pad=0.35)
    fig.savefig(FIG_DIR / "fig7_pt_early.pdf")
    plt.close(fig)


# ============================================================
# Generate Paper Metrics & LaTeX Tables
# ============================================================
def write_tex_metrics(bd):
    total_runs = len(SUMMARY)
    total_logical = sum(int(r["logical_reads"]) for r in SUMMARY)
    total_replicas = sum(int(r["replica_reads"]) for r in SUMMARY)
    total_bytes = sum(int(r["replica_bytes"]) for r in SUMMARY)
    failed = sum(int(r["failed_logical"]) for r in SUMMARY)
    invalid = sum(int(r["invalid_replicas"]) for r in SUMMARY)
    assert failed == 0 and invalid == 0

    # Calibration numbers
    da_rates = [float(r["useful_reads_per_sec"]) for r in CAL_SUM if r["mode"] == "disk-a"]
    db_rates = [float(r["useful_reads_per_sec"]) for r in CAL_SUM if r["mode"] == "disk-b"]
    da_p99 = statistics.median(float(r["p99_us"]) / 1000.0 for r in CAL_SUM if r["mode"] == "disk-a")
    db_p99 = statistics.median(float(r["p99_us"]) / 1000.0 for r in CAL_SUM if r["mode"] == "disk-b")
    da_mean = sum(da_rates) / len(da_rates)
    db_mean = sum(db_rates) / len(db_rates)

    tns = [int(r["transition_ns"]) / 1e9 for r in SUMMARY if r["interference"] == "transition"]

    # Helper for reductions
    def pct_red(a, b):
        return 100.0 * (1.0 - a / b)

    s120_a_lb = stat(120, "a", "less-busy", 0, 0, 0)
    s120_a_b21 = stat(120, "a", "budget", 9566, 2, 1)
    s120_a_fx90 = stat(120, "a", "fixed", 9566, 0, 0)
    s120_a_fx16 = stat(120, "a", "fixed", 16000, 0, 0)
    s120_a_fx12 = stat(120, "a", "fixed", 12500, 0, 0)
    s120_a_b44_12 = stat(120, "a", "budget", 12500, 4, 4)

    s120_b_lb = stat(120, "b", "less-busy", 0, 0, 0)
    s120_b_b21 = stat(120, "b", "budget", 9566, 2, 1)
    s120_b_fx90 = stat(120, "b", "fixed", 9566, 0, 0)
    s120_b_fx16 = stat(120, "b", "fixed", 16000, 0, 0)

    s120_ab_lb = stat(120, "both", "less-busy", 0, 0, 0)
    s120_ab_fx90 = stat(120, "both", "fixed", 9566, 0, 0)
    s120_ab_b21 = stat(120, "both", "budget", 9566, 2, 1)
    s120_ab_fx22 = stat(120, "both", "fixed", 22000, 0, 0)

    s240_n_rr = stat(240, "none", "round-robin", 0, 0, 0)
    s240_n_lb = stat(240, "none", "less-busy", 0, 0, 0)
    s240_n_fx90 = stat(240, "none", "fixed", 9566, 0, 0)
    s240_n_fx22 = stat(240, "none", "fixed", 22000, 0, 0)
    s240_n_b21 = stat(240, "none", "budget", 9566, 2, 1)

    s240_a_lb = stat(240, "a", "less-busy", 0, 0, 0)
    s240_a_b21 = stat(240, "a", "budget", 9566, 2, 1)
    s240_a_fx16 = stat(240, "a", "fixed", 16000, 0, 0)
    s240_a_b44_12 = stat(240, "a", "budget", 12500, 4, 4)

    s240_ab_lb = stat(240, "both", "less-busy", 0, 0, 0)
    s240_ab_fx90 = stat(240, "both", "fixed", 9566, 0, 0)
    s240_ab_fx22 = stat(240, "both", "fixed", 22000, 0, 0)
    s240_ab_fx16 = stat(240, "both", "fixed", 16000, 0, 0)
    s240_ab_b11 = stat(240, "both", "budget", 9566, 1, 1)
    s240_ab_b21 = stat(240, "both", "budget", 9566, 2, 1)
    s240_ab_b41 = stat(240, "both", "budget", 9566, 4, 1)
    s240_ab_b42 = stat(240, "both", "budget", 9566, 4, 2)
    s240_ab_b44 = stat(240, "both", "budget", 9566, 4, 4)
    s240_ab_b44_12 = stat(240, "both", "budget", 12500, 4, 4)
    s240_ab_b10 = stat(240, "both", "budget", 9566, 1, 0)
    s240_ab_b20 = stat(240, "both", "budget", 9566, 2, 0)
    s240_ab_b40 = stat(240, "both", "budget", 9566, 4, 0)
    s240_ab_e10 = stat(240, "both", "budget-early", 9566, 1, 0)
    s240_ab_e20 = stat(240, "both", "budget-early", 9566, 2, 0)
    s240_ab_e40 = stat(240, "both", "budget-early", 9566, 4, 0)

    tr_b_e40 = pstat("both", "budget-early", 9566, 4, 0)
    tr_b_d40 = pstat("both", "budget", 9566, 4, 0)

    lines = [
        "% Auto-generated by paper/build_artifacts.py from results/m4-unified-10s-r5 — do not edit manually.",
        f"\\newcommand{{\\TotalRuns}}{{{total_runs:,}}}",
        f"\\newcommand{{\\TotalLogicalReads}}{{{total_logical:,}}}",
        f"\\newcommand{{\\TotalReplicaReads}}{{{total_replicas:,}}}",
        f"\\newcommand{{\\TotalReplicaBytes}}{{{total_bytes:,}}}",
        f"\\newcommand{{\\RateLow}}{{120}}",
        f"\\newcommand{{\\RateHigh}}{{240}}",
        f"\\newcommand{{\\DeltaPsevenfive}}{{8.007}}",
        f"\\newcommand{{\\DeltaPninety}}{{9.566}}",
        f"\\newcommand{{\\DeltaPninetyFive}}{{10.207}}",
        f"\\newcommand{{\\CalDriveAPnn}}{{{da_p99:.2f}}}",
        f"\\newcommand{{\\CalDriveARate}}{{{da_mean:.2f}}}",
        f"\\newcommand{{\\CalDriveBPnn}}{{{db_p99:.2f}}}",
        f"\\newcommand{{\\CalDriveBRate}}{{{db_mean:.2f}}}",
        f"\\newcommand{{\\TransMinS}}{{{min(tns):.5f}}}",
        f"\\newcommand{{\\TransMaxS}}{{{max(tns):.5f}}}",
        f"\\newcommand{{\\RedLightA}}{{{pct_red(s120_a_b21['p99'], s120_a_lb['p99']):.1f}}}",
        f"\\newcommand{{\\RedLightB}}{{{pct_red(s120_b_b21['p99'], s120_b_lb['p99']):.1f}}}",
        f"\\newcommand{{\\RedModBothFix}}{{{pct_red(s240_ab_fx90['p99'], s240_ab_lb['p99']):.1f}}}",
        f"\\newcommand{{\\EarlyTrMaxLos}}{{18}}",
    ]

    # Table I rows for unified 10s x 5 operating points
    table_rows = [
        ("120, A", "Less-busy-first", s120_a_lb),
        ("120, A", r"Fixed ($\Delta{=}p_{90}$)", s120_a_fx90),
        ("120, A", r"Fixed ($\Delta{=}16.0$ ms)", s120_a_fx16),
        ("120, A", r"Budget (2, 1, $p_{90}$)", s120_a_b21),
        ("120, A", r"Budget (4, 4, 12.5 ms)", s120_a_b44_12),
        None,
        ("120, Both", "Less-busy-first", s120_ab_lb),
        ("120, Both", r"Fixed ($\Delta{=}p_{90}$)", s120_ab_fx90),
        ("120, Both", r"Fixed ($\Delta{=}22.0$ ms)", s120_ab_fx22),
        ("120, Both", r"Budget (2, 1, $p_{90}$)", s120_ab_b21),
        None,
        ("240, None", "Less-busy-first", s240_n_lb),
        ("240, None", r"Fixed ($\Delta{=}p_{90}$)", s240_n_fx90),
        ("240, None", r"Fixed ($\Delta{=}22.0$ ms)", s240_n_fx22),
        ("240, None", r"Budget (2, 1, $p_{90}$)", s240_n_b21),
        None,
        ("240, Both", "Less-busy-first", s240_ab_lb),
        ("240, Both", r"Fixed ($\Delta{=}p_{90}$)", s240_ab_fx90),
        ("240, Both", r"Fixed ($\Delta{=}16.0$ ms)", s240_ab_fx16),
        ("240, Both", r"Fixed ($\Delta{=}22.0$ ms)", s240_ab_fx22),
        ("240, Both", r"Budget (2, 1, $p_{90}$)", s240_ab_b21),
        ("240, Both", r"Budget (4, 4, $p_{90}$)", s240_ab_b44),
        ("240, Both", r"Budget (4, 4, 12.5 ms)", s240_ab_b44_12),
        ("240, Both", r"Early rel. (2, 0, $p_{90}$)", s240_ab_e20),
    ]

    tfile = PAPER / "generated_table1.tex"
    tlines = []
    for item in table_rows:
        if item is None:
            tlines.append(r"\midrule")
            continue
        cond, pol, d = item
        tlines.append(
            f"{cond} & {pol} & {d['p99']:.2f} & {d['rps']:.3f} & {d['los_max']} \\\\"
        )
    tlines.append(r"\bottomrule")
    tfile.write_text("\n".join(tlines) + "\n", encoding="utf-8")
    (PAPER / "generated_metrics.tex").write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Save JSON summary for paper drafting reference
    digest = {
        "bd": {f"{k[0]}|{k[1]}": v for k, v in bd.items()},
        "cal_a_rate": da_mean, "cal_a_p99": da_p99,
        "cal_b_rate": db_mean, "cal_b_p99": db_p99,
        "s120_a": {"lb": s120_a_lb, "b21": s120_a_b21, "fx90": s120_a_fx90, "fx12": s120_a_fx12, "fx16": s120_a_fx16, "b44_12": s120_a_b44_12},
        "s120_b": {"lb": s120_b_lb, "b21": s120_b_b21, "fx90": s120_b_fx90, "fx16": s120_b_fx16},
        "s120_ab": {"lb": s120_ab_lb, "b21": s120_ab_b21, "fx90": s120_ab_fx90, "fx22": s120_ab_fx22},
        "s240_n": {"rr": s240_n_rr, "lb": s240_n_lb, "fx90": s240_n_fx90, "fx22": s240_n_fx22, "b21": s240_n_b21},
        "s240_a": {"lb": s240_a_lb, "b21": s240_a_b21, "fx16": s240_a_fx16, "b44_12": s240_a_b44_12},
        "s240_ab": {
            "lb": s240_ab_lb, "fx90": s240_ab_fx90, "fx16": s240_ab_fx16, "fx22": s240_ab_fx22,
            "b11": s240_ab_b11, "b21": s240_ab_b21, "b41": s240_ab_b41, "b42": s240_ab_b42, "b44": s240_ab_b44,
            "b44_12": s240_ab_b44_12, "b10": s240_ab_b10, "b20": s240_ab_b20, "b40": s240_ab_b40,
            "e10": s240_ab_e10, "e20": s240_ab_e20, "e40": s240_ab_e40,
        },
        "tr_b": {"d40": tr_b_d40, "e40": tr_b_e40},
        "totals": {"runs": total_runs, "logical": total_logical, "replicas": total_replicas, "bytes": total_bytes},
    }
    (PAPER / "metrics_digest.json").write_text(json.dumps(digest, indent=2) + "\n", encoding="utf-8")
    print(f"Generated 7 figures and metrics ({total_runs} runs, {total_logical:,} logical reads).")


if __name__ == "__main__":
    build_fig1()
    build_fig2()
    build_fig3()
    bd = build_fig4()
    build_fig5()
    build_fig6()
    build_fig7()
    write_tex_metrics(bd)
