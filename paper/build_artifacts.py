#!/usr/bin/env python3
"""Generate publication-quality conference figures (fig1..fig6), bootstrap-validated
LaTeX tables, and generated_metrics.tex directly from results/conf-digest/."""
import csv
import json
import math
from pathlib import Path
from statistics import median
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from analyze_conference import bootstrap_median_ci, paired_pct_ci, read_summary

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

DIGEST = ROOT / "results" / "conf-digest"
OUT_DIR = Path(__file__).resolve().parent
FIG_DIR = OUT_DIR / "figures"

plt.rcParams.update({
    "font.family": "serif",
    "font.size": 8.5,
    "axes.titlesize": 9.0,
    "axes.labelsize": 8.5,
    "xtick.labelsize": 7.8,
    "ytick.labelsize": 7.8,
    "legend.fontsize": 7.5,
    "axes.spines.top": False,
    "axes.spines.right": False,
    "figure.dpi": 300,
    "pdf.fonttype": 42,
    "ps.fonttype": 42,
})

# Colorblind-safe Okabe-Ito palette
C_GRAY = "#5a636a"
C_BLUE = "#0072B2"
C_ORANGE = "#D55E00"
C_GREEN = "#009E73"
C_PURPLE = "#CC79A7"
C_SKY = "#56B4E9"
C_GOLD = "#E69F00"
C_BLACK = "#1a1f24"


def group_rows(rows):
    by = {}
    for r in rows:
        k = (r["scenario"], int(r["rate"]), r["label"])
        by.setdefault(k, []).append(r)
    return by


def med_ci(grp, field, scale=1.0):
    ci = bootstrap_median_ci([float(r[field]) * scale for r in grp])
    return ci["med"], ci["med"] - ci["lo"], ci["hi"] - ci["med"], ci


def build_fig1_steady_pareto(steady_g, out_path):
    """Equal-cost steady-state Pareto frontier across all 5 mechanisms on 16 GiB."""
    fig, axes = plt.subplots(2, 2, figsize=(7.6, 5.2), sharey=False)
    panels = [
        (axes[0, 0], "a", 198, "198 reads/s, Drive A Busy (40% cap.)"),
        (axes[0, 1], "both", 198, "198 reads/s, Both Drives Busy (40% cap.)"),
        (axes[1, 0], "a", 357, "357 reads/s, Drive A Busy (72% cap.)"),
        (axes[1, 1], "both", 357, "357 reads/s, Both Drives Busy (72% cap.)"),
    ]
    fix_order = [("fix-p75", "p75"), ("fix-p90", "p90"), ("fix-d13", "1.3p90"),
                 ("fix-d17", "1.7p90"), ("fix-d23", "2.3p90")]
    sr_order = [("singler-10", "SR.10"), ("singler-20", "SR.20"), ("singler-35", "SR.35")]
    rc_order = [("ratecap-10", "RC.10"), ("ratecap-20", "RC.20"), ("ratecap-35", "RC.35")]

    for ax, scen, rate, title in panels:
        lb_g = steady_g[(scen, rate, "lb")]
        lb_y, lb_lo, lb_hi, _ = med_ci(lb_g, "p99_us", 1e-3)
        ax.axhline(lb_y, color=C_BLUE, ls="--", lw=1.0, alpha=0.75, zorder=1)
        ax.scatter([1.0], [lb_y], color=C_BLUE, marker="o", s=38, zorder=4, label="Less-Busy (baseline)")

        # Fixed Delta curve
        fx_x, fx_y, fx_ex, fx_ey = [], [], [], []
        for lbl, short in fix_order:
            g = steady_g[(scen, rate, lbl)]
            xm, xl, xh, _ = med_ci(g, "replicas_per_success")
            ym, yl, yh, _ = med_ci(g, "p99_us", 1e-3)
            fx_x.append(xm); fx_y.append(ym)
            fx_ex.append((xl, xh)); fx_ey.append((yl, yh))
        ax.plot(fx_x, fx_y, color=C_ORANGE, lw=1.4, zorder=3)
        ax.errorbar(fx_x, fx_y, xerr=np.array(fx_ex).T, yerr=np.array(fx_ey).T,
                    fmt="^", color=C_ORANGE, ms=5.5, elinewidth=0.9, capsize=2, zorder=4,
                    label=r"Fixed-Delay ($\Delta$ sweep)")
        # Selective non-overlapping annotations on Fixed endpoints/knee
        for i, (_, short) in enumerate(fix_order):
            if i == 1:
                ax.annotate(short, (fx_x[i], fx_y[i]), textcoords="offset points",
                            xytext=(4, 6), fontsize=6.5, color=C_ORANGE)
            elif i == 3:
                ox_f, oy_f = (
                    (-30, -3) if (scen, rate) == ("a", 198)
                    else (-12, -13) if (scen, rate) == ("both", 198)
                    else (4, -10)
                )
                ax.annotate(short, (fx_x[i], fx_y[i]), textcoords="offset points",
                            xytext=(ox_f, oy_f), fontsize=6.5, color=C_ORANGE)
            elif i == 4:
                ax.annotate(short, (fx_x[i], fx_y[i]), textcoords="offset points",
                            xytext=(4, 5), fontsize=6.5, color=C_ORANGE)

        # SingleR points
        sx, sy, sey = [], [], []
        for lbl, _ in sr_order:
            g = steady_g[(scen, rate, lbl)]
            xm, _, _, _ = med_ci(g, "replicas_per_success")
            ym, yl, yh, _ = med_ci(g, "p99_us", 1e-3)
            sx.append(xm); sy.append(ym); sey.append((yl, yh))
        ax.errorbar(sx, sy, yerr=np.array(sey).T, fmt="D", color=C_PURPLE, ms=4.5,
                    elinewidth=0.8, capsize=2, alpha=0.88, zorder=4, label=r"SingleR ($d^*,q^*$)")

        # Finagle Rate-Cap
        rx, ry, rey = [], [], []
        for lbl, short in rc_order:
            g = steady_g[(scen, rate, lbl)]
            xm, _, _, _ = med_ci(g, "replicas_per_success")
            ym, yl, yh, _ = med_ci(g, "p99_us", 1e-3)
            rx.append(xm); ry.append(ym); rey.append((yl, yh))
        ax.plot(rx, ry, color=C_SKY, ls=":", lw=1.2, zorder=3)
        ax.errorbar(rx, ry, yerr=np.array(rey).T, fmt="s", color=C_SKY, ms=4.8,
                    markeredgecolor="#1d5b79", elinewidth=0.9, capsize=2, zorder=4,
                    label=r"Finagle Rate-Cap ($\beta\in\{.1,.2,.35\}$)")

        # Budget Drain (2,1) and (4,4)
        for lbl, mk, lbl_txt, ox, oy in (
            ("bud-2-1", "P", "Bud(2,1)", 4, 12 if (scen, rate) == ("a", 357) else 5),
            ("bud-4-4", "o", "Bud(4,4)",
             -14 if (scen, rate) == ("a", 198) else (6 if (scen, rate) == ("both", 198) else 5),
             -14 if (scen, rate) == ("a", 198) else (5 if (scen, rate) == ("both", 198) else (7 if (scen, rate) == ("a", 357) else -5))),
        ):
            g = steady_g[(scen, rate, lbl)]
            xm, xl, xh, _ = med_ci(g, "replicas_per_success")
            ym, yl, yh, _ = med_ci(g, "p99_us", 1e-3)
            ax.errorbar([xm], [ym], xerr=[[xl], [xh]], yerr=[[yl], [yh]],
                        fmt=mk, color=C_GREEN, ms=6.2, markeredgecolor=C_BLACK,
                        elinewidth=1.0, capsize=2.2, zorder=6,
                        label="Drain Budget (2,1) & (4,4)" if lbl == "bud-4-4" else None)
            ax.annotate(lbl_txt, (xm, ym), textcoords="offset points",
                        xytext=(ox, oy), fontsize=6.5, fontweight="bold", color=C_GREEN)

        # Adaptive
        for lbl, mk, lbl_txt in (("adapt-13", "*", "Adapt"), ("adapt-bud-4-4", "v", "AdBud")):
            g = steady_g[(scen, rate, lbl)]
            xm, _, _, _ = med_ci(g, "replicas_per_success")
            ym, yl, yh, _ = med_ci(g, "p99_us", 1e-3)
            ax.errorbar([xm], [ym], yerr=[[yl], [yh]], fmt=mk, color=C_GOLD,
                        ms=6.8 if mk == "*" else 5.2, markeredgecolor=C_BLACK,
                        elinewidth=0.9, capsize=2, zorder=5,
                        label=r"Adaptive $\Delta$ & Adapt-Bud" if lbl == "adapt-13" else None)
            if lbl == "adapt-13" and rate == 357:
                ax.annotate(lbl_txt, (xm, ym), textcoords="offset points",
                            xytext=(5, -12), fontsize=6.5, fontweight="bold", color="#9c6800")

        ax.set_title(title, pad=4)
        ax.set_xlabel("Replica Reads per Logical Success")
        ax.set_ylabel("Median p99 Latency (ms)")
        ax.set_xlim(0.96, 1.90)
        ax.grid(alpha=0.22, ls=":")

    handles, labels = axes[0, 0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=3, frameon=True,
               facecolor="white", framealpha=0.95, bbox_to_anchor=(0.5, -0.01))
    fig.tight_layout(rect=(0, 0.11, 1, 1.0))
    fig.savefig(out_path)
    plt.close(fig)


def build_fig2_per_repeat_hygiene(steady_g, out_path):
    """Per-repeat 10-run distributions (H1/Phase 1) + periodic 10.05s stall forensics."""
    fig, (ax_sc, ax_st) = plt.subplots(1, 2, figsize=(7.6, 3.0),
                                       gridspec_kw={"width_ratios": [1.55, 1.0]})
    pols = [("lb", "LB", C_BLUE), ("fix-p90", r"Fix($p_{90}$)", C_ORANGE),
            ("fix-d17", r"Fix(1.7$p_{90}$)", "#b53f00"), ("ratecap-20", "RC(.20)", C_SKY),
            ("bud-4-4", "Bud(4,4)", C_GREEN), ("adapt-13", "Adapt", C_GOLD)]

    rng = np.random.default_rng(720)
    xticks, xlabels = [], []
    for cond_idx, (scen, rate, cname) in enumerate((("a", 198, "198-A"), ("both", 357, "357-Both"))):
        base_x = cond_idx * (len(pols) + 1.2)
        for pi, (lbl, short, col) in enumerate(pols):
            x0 = base_x + pi
            pts = [float(r["p99_us"]) / 1000.0 for r in steady_g[(scen, rate, lbl)]]
            jx = x0 + rng.uniform(-0.18, 0.18, size=len(pts))
            ax_sc.scatter(jx, pts, color=col, s=16, alpha=0.52, edgecolors="none", zorder=3)
            m, lo, hi, _ = med_ci(steady_g[(scen, rate, lbl)], "p99_us", 1e-3)
            ax_sc.errorbar([x0], [m], yerr=[[lo], [hi]], fmt="_", color=C_BLACK,
                           ms=9, mew=1.8, elinewidth=1.4, capsize=3, zorder=5)
            xticks.append(x0)
            xlabels.append(short)
        ax_sc.text(base_x + (len(pols) - 1) / 2, 206, cname, ha="center",
                   fontsize=8.2, fontweight="bold", color=C_BLACK)
    ax_sc.axvline(len(pols) + 0.1, color="#cccccc", ls="--", lw=1.0)
    ax_sc.set_xticks(xticks)
    ax_sc.set_xticklabels(xlabels, rotation=28, ha="right", fontsize=7.0)
    ax_sc.set_ylabel("Per-Repeat p99 Latency (ms)")
    ax_sc.set_ylim(35, 222)
    ax_sc.set_title("Per-Repeat Stability Across 10 Repetitions (16 GiB)", pad=5)
    ax_sc.grid(axis="y", alpha=0.22, ls=":")

    # Right panel: Observed Phase 1 HDD stall root cause (diagnose_linux Drive A + warm 6000-read loop)
    cold_t = [0.0, 0.459, 10.458]
    cold_ms = [458.44, 136.28, 46.16]
    warm_t = [8.762, 18.808, 28.855]
    warm_ms = [37.10, 50.73, 36.25]
    ax_st.stem(cold_t, cold_ms, linefmt=C_ORANGE, markerfmt="o", basefmt=" ",
               label="Cold drive (unloaded head wake)")
    ax_st.stem(warm_t, warm_ms, linefmt=C_BLUE, markerfmt="s", basefmt=" ",
               label=r"Post-warmup (6,000 reads; $\Delta t = 10.05$ s)")
    ax_st.axhline(10.15, color=C_GREEN, ls="--", lw=1.0, label="Steady depth-1 p99 (10.15 ms)")
    ax_st.annotate("Cold wake\n458 ms", (0.0, 458.44), xytext=(3.8, 420),
                   arrowprops=dict(arrowstyle="->", color=C_ORANGE, lw=0.9),
                   fontsize=7.0, color=C_ORANGE, fontweight="bold")
    ax_st.annotate(r"$\Delta t = 10.046$ s", xy=(13.8, 52), xytext=(11.5, 115),
                   fontsize=7.0, color=C_BLUE, fontweight="bold")
    ax_st.annotate("", xy=(8.762, 75), xytext=(18.808, 75),
                   arrowprops=dict(arrowstyle="<->", color=C_BLUE, lw=0.9))
    ax_st.annotate("", xy=(18.808, 75), xytext=(28.855, 75),
                   arrowprops=dict(arrowstyle="<->", color=C_BLUE, lw=0.9))
    ax_st.set_xlim(-1.2, 31.5)
    ax_st.set_ylim(0, 505)
    ax_st.set_xlabel("Elapsed Run Time (s)")
    ax_st.set_ylabel("Single-Read Stall Spike (ms)")
    ax_st.set_title("Phase 1 Stall Cause: Wake & 10.05 s Cycle", pad=5)
    ax_st.legend(loc="center right", bbox_to_anchor=(1.0, 0.56), fontsize=6.4, frameon=True, framealpha=0.94)
    ax_st.grid(alpha=0.22, ls=":")

    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def build_fig3_overload_collapse(ov_g, model, out_path):
    """H2 Overload collapse across 223..526 reads/s (none) + analytic model + loser bounds."""
    fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(7.6, 2.9),
                                        gridspec_kw={"width_ratios": [1.15, 1.15, 0.95]})
    rates = [223, 372, 456, 526]
    series = [
        ("lb", "Less-Busy", C_BLUE, "o", "-"),
        ("bud-2-1", "Bud(2,1)", "#006046", "P", "-"),
        ("bud-4-4", "Bud(4,4)", C_GREEN, "s", "-"),
        ("adapt-bud-4-4", "Adapt-Bud(4,4)", C_GOLD, "v", "--"),
        ("ratecap-20", "Rate-Cap(20%)", C_SKY, "D", "-."),
        ("early-4-0", "Early-Rel(4,0)", C_PURPLE, "X", "--"),
        ("fix-d17", r"Fixed(1.7$p_{90}$)", "#a63603", "^", ":"),
        ("fix-p90", r"Fixed($p_{90}$)", C_ORANGE, "^", "-"),
    ]

    for lbl, name, col, mk, ls in series:
        ys, e_lo, e_hi = [], [], []
        gps, g_lo, g_hi = [], [], []
        for r in rates:
            g = ov_g[("none", r, lbl)]
            ym, yl, yh, _ = med_ci(g, "p99_us", 1e-3)
            gm, gl, gh, _ = med_ci(g, "useful_reads_per_sec")
            ys.append(ym); e_lo.append(yl); e_hi.append(yh)
            gps.append(gm); g_lo.append(gl); g_hi.append(gh)
        ax1.errorbar(rates, ys, yerr=[e_lo, e_hi], color=col, marker=mk, ls=ls,
                     ms=4.3, lw=1.25, capsize=1.8, label=name)
        ax2.errorbar(rates, gps, yerr=[g_lo, g_hi], color=col, marker=mk, ls=ls,
                     ms=4.3, lw=1.25, capsize=1.8)

    # Analytic predictions dashed stars on ax2
    pred_map = {(p["rate"], p["label"]): p["pred_goodput"] for p in model.get("predictions", [])}
    for lbl, col in (("bud-4-4", C_GREEN), ("ratecap-20", C_SKY), ("fix-d17", "#a63603"), ("fix-p90", C_ORANGE)):
        px = [r for r in rates if (r, lbl) in pred_map]
        py = [pred_map[(r, lbl)] for r in px]
        ax2.plot(px, py, color=col, ls="none", marker="*", ms=6.0, alpha=0.6)
    ax2.plot(rates, rates, color="#999999", ls="--", lw=0.9, label="Offered = Goodput")
    ax2.axhline(model["c_single_iops"], color=C_BLUE, ls=":", lw=1.0)
    ax2.text(230, model["c_single_iops"] + 8, f"Cap {model['c_single_iops']:.0f}/s\nModel R²={model['goodput_r2']:.4f}",
             fontsize=6.6, color=C_BLACK)

    ax1.set_yscale("log")
    ax1.set_title("Tail Latency (16 GiB, Clean)", pad=4)
    ax1.set_xlabel("Offered Load (reads/s)")
    ax1.set_ylabel("Median p99 Latency (ms, log)")
    ax1.set_xticks(rates)
    ax1.grid(alpha=0.22, ls=":")

    ax2.set_title("Goodput & Analytic Fit", pad=4)
    ax2.set_xlabel("Offered Load (reads/s)")
    ax2.set_ylabel("Sustained Goodput (reads/s)")
    ax2.set_xticks(rates)
    ax2.set_ylim(200, 540)
    ax2.grid(alpha=0.22, ls=":")

    # Right panel: Residual losers L_p99 & PeakL at 456 reads/s (none)
    bar_pols = [("bud-2-1", "Bud2,1", C_GREEN), ("bud-4-4", "Bud4,4", C_GREEN),
                ("adapt-bud-4-4", "AdBud", C_GOLD), ("ratecap-20", "RC.20", C_SKY),
                ("early-4-0", "Early", C_PURPLE), ("fix-d17", "Fix1.7", "#a63603"),
                ("fix-p90", "Fixp90", C_ORANGE), ("fix-cancel", "FixCan", "#555555")]
    xs = np.arange(len(bar_pols))
    lp99s = [median(float(x["losers_p99"]) for x in ov_g[("none", 456, p[0])]) for p in bar_pols]
    peaks = [max(int(x["peak_outstanding_losers"]) for x in ov_g[("none", 456, p[0])]) for p in bar_pols]
    cols = [p[2] for p in bar_pols]
    ax3.bar(xs, lp99s, width=0.58, color=cols, edgecolor=C_BLACK, lw=0.6, label=r"$L_{p99}$ (time-weighted)")
    ax3.scatter(xs, peaks, color=C_BLACK, marker="_", s=95, lw=1.8, zorder=5, label="Max peak L")
    ax3.axhline(4.0, color=C_GREEN, ls="--", lw=0.9)
    ax3.set_xticks(xs)
    ax3.set_xticklabels([p[1] for p in bar_pols], rotation=35, ha="right", fontsize=6.8)
    ax3.set_ylabel("Concurrent Residual Losers")
    ax3.set_title("Losers @ 456 reads/s (none)", pad=4)
    ax3.set_ylim(0, 42)
    ax3.legend(loc="upper left", fontsize=6.4, frameon=True)
    ax3.grid(axis="y", alpha=0.22, ls=":")

    handles, labels = ax1.get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=4, frameon=True,
               facecolor="white", bbox_to_anchor=(0.5, -0.02))
    fig.tight_layout(rect=(0, 0.14, 1, 1.0))
    fig.savefig(out_path)
    plt.close(fig)


def build_fig4_stall_burst(stall_ts, burst_g, out_path):
    """H2 dynamic trajectory: metastable collapse in stall-recovery + bursty arrival bars."""
    fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(7.6, 2.85),
                                        gridspec_kw={"width_ratios": [1.1, 1.0, 0.95]})
    ts_by = {}
    for r in stall_ts:
        ts_by.setdefault(r["label"], []).append(r)

    curves = [
        ("lb", "Less-Busy", C_BLUE, "-"),
        ("bud-4-4", "Bud(4,4)", C_GREEN, "-"),
        ("adapt-bud-4-4", "Adapt-Bud(4,4)", C_GOLD, "--"),
        ("early-2-0", "Early-Rel(2,0)", C_PURPLE, "--"),
        ("ratecap-20", "Rate-Cap(20%)", C_SKY, "-."),
        ("fix-d17", r"Fixed(1.7$p_{90}$)", "#a63603", ":"),
        ("fix-p90", r"Fixed($p_{90}$)", C_ORANGE, "-"),
    ]
    for ax, yl in ((ax1, 3250), (ax2, 24.5)):
        ax.axvspan(6.0, 12.0, color="#fde8dc", alpha=0.75, zorder=0)
        ax.text(9.0, 0.96, "Burst noise", transform=ax.get_xaxis_transform(),
                ha="center", va="top", fontsize=6.6, color="#8a3200", fontweight="bold")
        ax.set_ylim(0, yl)

    for lbl, name, col, ls in curves:
        pts = sorted(ts_by[lbl], key=lambda x: float(x["t_mid_s"]))
        t = [float(x["t_mid_s"]) for x in pts]
        p99 = [float(x["p99_med_ms"]) for x in pts]
        lm = [float(x["l_mean_med"]) for x in pts]
        ax1.plot(t, p99, color=col, ls=ls, lw=1.35, label=name)
        ax2.plot(t, lm, color=col, ls=ls, lw=1.35)

    ax1.set_title(r"Window p99 ($t$), 422 reads/s", pad=4)
    ax1.set_xlabel("Elapsed Time (s)")
    ax1.set_ylabel("1 s Window p99 (ms)")
    ax1.set_ylim(0, 3250)
    ax1.grid(alpha=0.22, ls=":")

    ax2.set_title(r"Residual Losers $L_{\mathrm{mean}}(t)$", pad=4)
    ax2.set_xlabel("Elapsed Time (s)")
    ax2.set_ylabel("Mean In-Flight Losers")
    ax2.grid(alpha=0.22, ls=":")

    # Right panel: Conf-16g-burst at 322 reads/s (a vs none)
    bpols = [("lb-burst", "LB", C_BLUE), ("bud-2-1-burst", "Bud2,1", "#006046"),
             ("bud-4-4-burst", "Bud4,4", C_GREEN), ("ratecap-20-burst", "RC.20", C_SKY),
             ("early-4-0-burst", "Early", C_PURPLE), ("fix-p90-burst", "Fixp90", C_ORANGE)]
    x = np.arange(len(bpols))
    w = 0.36
    for si, (scen, offset, hatch, sname) in enumerate((("none", -w / 2, "", "Clean"), ("a", w / 2, "//", "Drive A busy"))):
        ms, elo, ehi = [], [], []
        for lbl, _, _ in bpols:
            ym, yl, yh, _ = med_ci(burst_g[(scen, 322, lbl)], "p99_us", 1e-3)
            ms.append(ym); elo.append(yl); ehi.append(yh)
        ax3.bar(x + offset, ms, width=w, yerr=[elo, ehi], capsize=1.5,
                color=[p[2] for p in bpols], edgecolor=C_BLACK, lw=0.6,
                hatch=hatch, alpha=0.88 if si == 0 else 0.68, label=sname)
    ax3.set_xticks(x)
    ax3.set_xticklabels([p[1] for p in bpols], rotation=35, ha="right", fontsize=6.8)
    ax3.set_ylabel("Median p99 (ms)")
    ax3.set_title("Bursty Arrivals (322/s base)", pad=4)
    ax3.legend(loc="upper left", fontsize=6.6, frameon=True)
    ax3.grid(axis="y", alpha=0.22, ls=":")

    handles, labels = ax1.get_legend_handles_labels()
    fig.legend(handles, labels, loc="lower center", ncol=4, frameon=True,
               facecolor="white", bbox_to_anchor=(0.5, -0.02))
    fig.tight_layout(rect=(0, 0.14, 1, 1.0))
    fig.savefig(out_path)
    plt.close(fig)


def build_fig5_nvme_cancel(nvme_g, cancel_txt, out_path):
    """Samsung 970 EVO NVMe contrast + cancel_probe breakdown."""
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7.6, 2.85),
                                   gridspec_kw={"width_ratios": [1.25, 1.0]})
    pols = [("lb-nvme", "LB", C_BLUE), ("bud-4-4-nvme", "Bud(4,4)", C_GREEN),
            ("ratecap-20-nvme", "RC(.20)", C_SKY), ("early-4-0-nvme", "Early", C_PURPLE),
            ("fix-p90-nvme", r"Fix($p_{90}$)", C_ORANGE), ("fix-async-can", "FixAsyncCan", "#444444")]
    x = np.arange(len(pols))
    w = 0.27
    for idx, (scen, rate, off, alpha, sname) in enumerate((
        ("none", 131483, -w, 0.92, "131k/s Clean"),
        ("a", 131483, 0.0, 0.65, "131k/s Noisy A"),
        ("none", 198236, w, 0.42, "198k/s Saturated"),
    )):
        ys = [median(float(r["p99_us"]) for r in nvme_g[(scen, rate, p[0])]) / 1000.0 for p in pols]
        ax1.bar(x + off, ys, width=w, color=[p[2] for p in pols], alpha=alpha,
                edgecolor=C_BLACK, lw=0.6, label=sname)
        if idx == 0:
            for xi, y in zip(x + off, ys):
                txt = f"{y:.2f}" if y < 5 else f"{y:.0f}"
                ax1.text(xi, y * 1.15, txt, ha="center", va="bottom", fontsize=6.3, color=C_BLACK)
    ax1.set_yscale("log")
    ax1.set_ylim(0.15, 11000)
    ax1.set_xticks(x)
    ax1.set_xticklabels([p[1] for p in pols], rotation=28, ha="right", fontsize=7.0)
    ax1.set_ylabel("Median p99 Latency (ms, log)")
    ax1.set_title("Samsung 970 EVO NVMe Contrast", pad=4)
    ax1.legend(loc="upper center", ncol=2, fontsize=6.1, frameon=True)
    ax1.grid(axis="y", alpha=0.22, ls=":")

    # Parse cancel-async-check.txt
    parsed = {}
    for line in cancel_txt.splitlines():
        if ":" not in line:
            continue
        k, rest = line.split(":", 1)
        kv = dict(item.split("=") for item in rest.strip().split() if "=" in item)
        parsed[k.strip()] = {kk: float(vv) for kk, vv in kv.items()}
    order = [("HDD_DEFAULT", "HDD\nDefault"), ("HDD_ASYNC", "HDD\nIOSQE_ASYNC"),
             ("NVME_DEF", "NVMe\nDefault"), ("NVME_ASYNC", "NVMe\nIOSQE_ASYNC")]
    cx = np.arange(len(order))
    ok_pct = [100.0 * parsed[k]["ok"] / parsed[k]["cancels"] for k, _ in order]
    eal_pct = [100.0 * parsed[k]["ealready"] / parsed[k]["cancels"] for k, _ in order]
    eno_pct = [100.0 * parsed[k]["enoent"] / parsed[k]["cancels"] for k, _ in order]
    ax2.bar(cx, ok_pct, width=0.55, color=C_GREEN, edgecolor=C_BLACK, lw=0.6, label="-ECANCELED (0)")
    ax2.bar(cx, eal_pct, bottom=ok_pct, width=0.55, color=C_GOLD, edgecolor=C_BLACK, lw=0.6, label="-EALREADY")
    bot2 = [a + b for a, b in zip(ok_pct, eal_pct)]
    ax2.bar(cx, eno_pct, bottom=bot2, width=0.55, color=C_ORANGE, edgecolor=C_BLACK, lw=0.6, label="-ENOENT")
    for xi, (k, _) in enumerate(order):
        dp = parsed[k]["drain_p50_ms"]
        ax2.text(xi, 102, f"drain\n{dp:.2f}ms", ha="center", va="bottom", fontsize=6.2, color=C_BLACK)
    ax2.set_ylim(0, 146)
    ax2.set_xticks(cx)
    ax2.set_xticklabels([lbl for _, lbl in order], fontsize=6.8)
    ax2.set_ylabel("Cancel CQE Outcome (%)")
    ax2.set_title("io_uring_prep_cancel Outcomes (D=16)", pad=4)
    ax2.legend(loc="upper center", ncol=3, fontsize=5.8, frameon=True)
    ax2.grid(axis="y", alpha=0.22, ls=":")

    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def build_fig6_generalization(steady_g, p512_g, nvme_g, rw_g, tr_g, out_path):
    """H3 transferability across span/media + 70/30 mixed R/W + locality trace."""
    fig, (ax1, ax2, ax3) = plt.subplots(1, 3, figsize=(7.6, 2.85),
                                        gridspec_kw={"width_ratios": [1.05, 1.0, 0.95]})

    # Left: Normalized p99 / LB across 3 hardware/span regimes vs Bud(4,4) & Adaptive
    configs_t = ["Base LB", "1.0x p90", "1.7x p90", "Bud(4,4)", "Adapt"]
    # 512 MiB depth-16 noisy A @ 464/s (60% cap; fix-p90=22.5ms, fix-16ms=38.3ms)
    lb_512 = median(float(r["p99_us"]) for r in p512_g[("a", 464, "lb")])
    vals_512 = [
        1.0,
        median(float(r["p99_us"]) for r in p512_g[("a", 464, "fix-p90")]) / lb_512,
        median(float(r["p99_us"]) for r in p512_g[("a", 464, "fix-16ms")]) / lb_512,
        median(float(r["p99_us"]) for r in p512_g[("a", 464, "bud-4-4")]) / lb_512,
        np.nan,
    ]
    # 16 GiB depth-16 noisy A @ 198/s (p90=23.4ms)
    lb_16g = median(float(r["p99_us"]) for r in steady_g[("a", 198, "lb")])
    vals_16g = [
        1.0,
        median(float(r["p99_us"]) for r in steady_g[("a", 198, "fix-p90")]) / lb_16g,
        median(float(r["p99_us"]) for r in steady_g[("a", 198, "fix-d17")]) / lb_16g,
        median(float(r["p99_us"]) for r in steady_g[("a", 198, "bud-4-4")]) / lb_16g,
        median(float(r["p99_us"]) for r in steady_g[("a", 198, "adapt-bud-4-4")]) / lb_16g,
    ]
    # NVMe 970 EVO @ 131k clean (p90=85us)
    lb_nv = median(float(r["p99_us"]) for r in nvme_g[("none", 131483, "lb-nvme")])
    vals_nv = [
        1.0,
        min(2.0, median(float(r["p99_us"]) for r in nvme_g[("none", 131483, "fix-p90-nvme")]) / lb_nv),
        np.nan,
        median(float(r["p99_us"]) for r in nvme_g[("none", 131483, "bud-4-4-nvme")]) / lb_nv,
        np.nan,
    ]
    tx = np.arange(len(configs_t))
    ax1.axhline(1.0, color="#888888", ls="--", lw=0.8)
    ax1.plot(tx[:4], vals_512[:4], color=C_ORANGE, marker="^", lw=1.3, label="512 MiB HDD (p90=22.5ms)")
    ax1.plot(tx, vals_16g, color=C_GREEN, marker="o", lw=1.4, label="16 GiB HDD (p90=23.4ms)")
    ax1.scatter([0, 3], [vals_nv[0], vals_nv[3]], color=C_BLUE, marker="s", s=34, zorder=5,
                label="970 EVO NVMe (p90=85us)")
    ax1.annotate(r"NVMe Fix($p_{90}$): 464x$\uparrow$", (1, 1.07), xytext=(0.1, 1.15), fontsize=6.0, color=C_BLUE)
    ax1.set_xticks(tx)
    ax1.set_xticklabels(configs_t, rotation=28, ha="right", fontsize=6.8)
    ax1.set_ylim(0.32, 1.48)
    ax1.set_ylabel("Normalized p99 (vs. LB)")
    ax1.set_title("Rule Transfer (270x Scale)", pad=4)
    ax1.legend(loc="upper right", fontsize=5.8, frameon=True)
    ax1.grid(alpha=0.22, ls=":")

    # Middle: Mixed 70/30 R/W at 198 & 357 (none, a)
    rw_pols = [("lb-rw", "LB", C_BLUE), ("bud-2-1-rw", "Bud2,1", "#006046"),
               ("bud-4-4-rw", "Bud4,4", C_GREEN), ("ratecap-20-rw", "RC.20", C_SKY),
               ("fix-d17-rw", "Fix1.7", "#a63603"), ("fix-p90-rw", "Fixp90", C_ORANGE)]
    rx = np.arange(len(rw_pols))
    w = 0.28
    for off, (scen, rate, al, lbl_s) in ((-w, ("none", 198, 0.9, "198 Clean")),
                                         (0.0, ("none", 357, 0.65, "357 Clean")),
                                         (w, ("a", 357, 0.42, "357 Noisy A"))):
        ys = [median(float(r["p99_us"]) for r in rw_g[(scen, rate, p[0])]) / 1000.0 for p in rw_pols]
        ax2.bar(rx + off, ys, width=w, color=[p[2] for p in rw_pols], alpha=al,
                edgecolor=C_BLACK, lw=0.5, label=lbl_s)
    ax2.set_xticks(rx)
    ax2.set_xticklabels([p[1] for p in rw_pols], rotation=32, ha="right", fontsize=6.8)
    ax2.set_ylabel("Median p99 (ms)")
    ax2.set_title("Mixed 70/30 Read/Write", pad=4)
    ax2.legend(loc="upper left", fontsize=6.2, frameon=True)
    ax2.grid(axis="y", alpha=0.22, ls=":")

    # Right: Locality trace (357/s none & a)
    tr_pols = [("lb-tr", "LB", C_BLUE), ("adapt-bud-tr", "AdBud", C_GOLD),
               ("bud-4-4-tr", "Bud4,4", C_GREEN), ("ratecap-20-tr", "RC.20", C_SKY),
               ("fix-d17-tr", "Fix1.7", "#a63603"), ("fix-p90-tr", "Fixp90", C_ORANGE)]
    kx = np.arange(len(tr_pols))
    w2 = 0.36
    for off, (scen, hatch, lbl_s) in ((-w2 / 2, ("none", "", "357 Clean")),
                                      (w2 / 2, ("a", "//", "357 Noisy A"))):
        ys = [median(float(r["p99_us"]) for r in tr_g[(scen, 357, p[0])]) / 1000.0 for p in tr_pols]
        ax3.bar(kx + off, ys, width=w2, color=[p[2] for p in tr_pols],
                edgecolor=C_BLACK, lw=0.5, hatch=hatch, alpha=0.85 if hatch == "" else 0.65, label=lbl_s)
    ax3.set_xticks(kx)
    ax3.set_xticklabels([p[1] for p in tr_pols], rotation=32, ha="right", fontsize=6.8)
    ax3.set_ylim(0, 134)
    ax3.set_ylabel("Median p99 (ms)")
    ax3.set_title("Locality + Seq + 20%W Trace", pad=4)
    ax3.legend(loc="upper right", fontsize=6.2, frameon=True)
    ax3.grid(axis="y", alpha=0.22, ls=":")

    fig.tight_layout()
    fig.savefig(out_path)
    plt.close(fig)


def main():
    FIG_DIR.mkdir(parents=True, exist_ok=True)
    for old in FIG_DIR.glob("*.pdf"):
        old.unlink()

    steady = read_summary(DIGEST / "conf-16g-steady-summary.csv")
    ov = read_summary(DIGEST / "conf-16g-overload-summary.csv")
    stall = read_summary(DIGEST / "conf-16g-stall-summary.csv")
    burst = read_summary(DIGEST / "conf-16g-burst-summary.csv")
    cancel_s = read_summary(DIGEST / "conf-16g-cancel-summary.csv")
    rw = read_summary(DIGEST / "conf-16g-rw70-summary.csv")
    tr = read_summary(DIGEST / "conf-16g-trace-summary.csv")
    nvme = read_summary(DIGEST / "conf-nvme-summary.csv")
    p512 = read_summary(DIGEST / "probe-cap-v1-summary.csv")

    steady_g = group_rows(steady)
    ov_g = group_rows(ov)
    stall_g = group_rows(stall)
    burst_g = group_rows(burst)
    rw_g = group_rows(rw)
    tr_g = group_rows(tr)
    nvme_g = group_rows(nvme)
    p512_g = group_rows(p512)

    rep = json.loads((DIGEST / "analysis_report.json").read_text())
    cal16 = json.loads((DIGEST / "cal-16g-summary.json").read_text())
    calnv = json.loads((DIGEST / "cal-nvme-summary.json").read_text())
    stall_ts = list(csv.DictReader(open(DIGEST / "stall-timeseries.csv")))
    cancel_txt = (DIGEST / "cancel-async-check.txt").read_text()

    build_fig1_steady_pareto(steady_g, FIG_DIR / "fig1_steady_pareto.pdf")
    build_fig2_per_repeat_hygiene(steady_g, FIG_DIR / "fig2_per_repeat_hygiene.pdf")
    build_fig3_overload_collapse(ov_g, rep["analytic_model"], FIG_DIR / "fig3_overload_collapse.pdf")
    build_fig4_stall_burst(stall_ts, burst_g, FIG_DIR / "fig4_stall_burst_recovery.pdf")
    build_fig5_nvme_cancel(nvme_g, cancel_txt, FIG_DIR / "fig5_nvme_cancel.pdf")
    build_fig6_generalization(steady_g, p512_g, nvme_g, rw_g, tr_g, FIG_DIR / "fig6_generalization.pdf")

    # Compute exact aggregate accounting across all conf-* suites + m4 baseline
    conf_files = list(DIGEST.glob("conf-*-summary.csv"))
    all_conf_rows = [r for p in conf_files for r in read_summary(p)]
    tot_runs = len(all_conf_rows)
    tot_lr = sum(int(r["logical_reads"]) for r in all_conf_rows)
    tot_rr = sum(int(r["replica_reads"]) for r in all_conf_rows)
    tot_bytes = sum(int(r["replica_bytes"]) for r in all_conf_rows)
    tot_fail = sum(int(r["failed_logical"]) for r in all_conf_rows)
    tot_inv = sum(int(r["invalid_replicas"]) for r in all_conf_rows)

    # Generate Table I (matched-cost steady + overload highlights with 95% CIs)
    t1_lines = []
    t1_rows = [
        ("198-A", "lb", steady_g[("a", 198, "lb")], "Less-busy"),
        ("", "bud-4-4", steady_g[("a", 198, "bud-4-4")], r"Bud(4,4)"),
        ("", "fix-d17", steady_g[("a", 198, "fix-d17")], r"Fix($1.7p_{90}$)"),
        ("", "ratecap-20", steady_g[("a", 198, "ratecap-20")], r"RC(.20)"),
        ("198-Both", "lb", steady_g[("both", 198, "lb")], "Less-busy"),
        ("", "ratecap-20", steady_g[("both", 198, "ratecap-20")], r"RC(.20)"),
        ("", "bud-4-4", steady_g[("both", 198, "bud-4-4")], r"Bud(4,4)"),
        ("", "fix-d17", steady_g[("both", 198, "fix-d17")], r"Fix($1.7p_{90}$)"),
        ("357-Both", "lb", steady_g[("both", 357, "lb")], "Less-busy"),
        ("", "adapt-13", steady_g[("both", 357, "adapt-13")], r"Adapt($1.3$)"),
        ("", "bud-4-4", steady_g[("both", 357, "bud-4-4")], r"Bud(4,4)"),
        ("", "ratecap-20", steady_g[("both", 357, "ratecap-20")], r"RC(.20)"),
        ("", "singler-10", steady_g[("both", 357, "singler-10")], r"SingleR(.1)"),
        ("456-Clean", "bud-4-4", ov_g[("none", 456, "bud-4-4")], r"Bud(4,4)"),
        ("", "ratecap-20", ov_g[("none", 456, "ratecap-20")], r"RC(.20)"),
        ("", "early-4-0", ov_g[("none", 456, "early-4-0")], r"Early(4,0)"),
        ("", "fix-d17", ov_g[("none", 456, "fix-d17")], r"Fix($1.7p_{90}$)"),
        ("", "fix-p90", ov_g[("none", 456, "fix-p90")], r"Fix($p_{90}$)"),
    ]
    for cond, _, grp, pname in t1_rows:
        m99, _, _, ci99 = med_ci(grp, "p99_us", 1e-3)
        m999, _, _, _ = med_ci(grp, "p999_us", 1e-3)
        mrps, _, _, _ = med_ci(grp, "replicas_per_success")
        mlp, _, _, _ = med_ci(grp, "losers_p99")
        pk = max(int(r["peak_outstanding_losers"]) for r in grp)
        prefix = f"\\midrule\n{cond}" if cond and t1_lines else cond
        t1_lines.append(
            f"{prefix} & {pname} & {m99:.1f} [{ci99['lo']:.1f},{ci99['hi']:.1f}] & "
            f"{m999:.1f} & {mrps:.3f} & {mlp:.1f}/{pk} \\\\"
        )
    t1_lines.append(r"\bottomrule")
    (OUT_DIR / "generated_table1.tex").write_text("\n".join(t1_lines) + "\n")

    # Table II: Analytic Saturation Model Validation
    t2_lines = []
    pred_lookup = {(p["rate"], p["label"]): p for p in rep["analytic_model"]["predictions"]}
    names = {"lb": "Less-busy", "bud-4-4": "Budget (4,4)", "ratecap-20": r"Rate-Cap ($\beta{=}0.20$)",
             "early-4-0": "Early-Rel (4,0)", "fix-d17": r"Fixed ($1.7p_{90}$)", "fix-p90": r"Fixed ($p_{90}$)"}
    for rate in (456, 526):
        first_in_rate = True
        for lbl in ("lb", "bud-4-4", "ratecap-20", "early-4-0", "fix-d17", "fix-p90"):
            p = pred_lookup[(rate, lbl)]
            prefix = (r"\midrule" + "\n" + str(rate)) if (first_in_rate and t2_lines) else (str(rate) if first_in_rate else "")
            first_in_rate = False
            t2_lines.append(
                f"{prefix} & {names[lbl]} & {p['obs_rep_suc']:.3f} & "
                f"{p['collapse_threshold_rate']:.1f} & {p['obs_goodput']:.1f} & {p['pred_goodput']:.1f} \\\\"
            )
    t2_lines.append(r"\bottomrule")
    (OUT_DIR / "generated_table2.tex").write_text("\n".join(t2_lines) + "\n")

    # Export TeX macros
    m_model = rep["analytic_model"]
    macros = {
        "ConfTotalRuns": f"{tot_runs:,}",
        "ConfTotalLogical": f"{tot_lr:,}",
        "ConfTotalReplicas": f"{tot_rr:,}",
        "ConfTotalGB": f"{tot_bytes / 1e9:.1f}",
        "ConfFailCount": str(tot_fail + tot_inv),
        "CalOneSixMax": str(cal16["combined_lb_iops"]),
        "CalOneSixPnine": f"{cal16['p90_us'] / 1000.0:.2f}",
        "CalNvmeMax": f"{calnv['combined_lb_iops']:,}",
        "CalNvmePnine": str(calnv["p90_us"]),
        "ModelCapSingle": f"{m_model['c_single_iops']:.1f}",
        "ModelAlpha": f"{m_model['seek_merge_alpha']:.3f}",
        "ModelRMSE": f"{m_model['goodput_rmse']:.2f}",
        "ModelRsq": f"{m_model['goodput_r2']:.4f}",
    }
    (OUT_DIR / "generated_metrics.tex").write_text(
        "\n".join(f"\\newcommand{{\\{k}}}{{{v}}}" for k, v in macros.items()) + "\n"
    )
    print("Generated 6 PDFs, Table I, Table II, and generated_metrics.tex cleanly.")


if __name__ == "__main__":
    main()
