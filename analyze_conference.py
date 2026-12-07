#!/usr/bin/env python3
"""Phase 4 conference statistical analysis:
- 10-repeat percentile bootstrap 95% confidence intervals
- Paired matched-replica comparisons (H1)
- Overload, stall-recovery, and burst collapse quantification (H2)
- Span/hardware delay-rule transfer comparison (H3)
- Analytic queue-utilization + metastable saturation model validation
"""
import argparse
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
import random
from statistics import median


def read_summary(path):
    with Path(path).open(newline="") as f:
        return list(csv.DictReader(f))


def bootstrap_median_ci(values, n_boot=5000, alpha=0.05, seed=720):
    vals = sorted(float(v) for v in values)
    n = len(vals)
    if n == 0:
        return {"med": math.nan, "lo": math.nan, "hi": math.nan, "min": math.nan, "max": math.nan}
    med = median(vals)
    if n == 1:
        return {"med": med, "lo": med, "hi": med, "min": vals[0], "max": vals[0]}
    rng = random.Random(seed)
    boots = []
    for _ in range(n_boot):
        sample = [vals[rng.randrange(n)] for _ in range(n)]
        boots.append(median(sample))
    boots.sort()
    lo_idx = max(0, int(math.floor((alpha / 2.0) * n_boot)))
    hi_idx = min(n_boot - 1, int(math.ceil((1.0 - alpha / 2.0) * n_boot)) - 1)
    return {"med": med, "lo": boots[lo_idx], "hi": boots[hi_idx], "min": vals[0], "max": vals[-1]}


def paired_pct_ci(rows_a, rows_b, metric, n_boot=5000, alpha=0.05, seed=720):
    """Paired bootstrap CI on % change (rows_a / rows_b - 1) * 100 matching by repeat."""
    map_a = {int(r["repeat"]): float(r[metric]) for r in rows_a}
    map_b = {int(r["repeat"]): float(r[metric]) for r in rows_b}
    common = sorted(set(map_a) & set(map_b))
    deltas = [100.0 * (map_a[k] / map_b[k] - 1.0) for k in common if map_b[k] > 0]
    return bootstrap_median_ci(deltas, n_boot=n_boot, alpha=alpha, seed=seed)


def fit_overload_analytic_model(overload_rows):
    """Validate simple metastable saturation & amplification model on overload suite:
    For sustained physical service limit mu_phys(rep_load), logical goodput G is bounded by
    min(offered_rate, mu_phys / effective_replicas_per_success).
    Models effective amplification from queue-gating self-throttle and checks goodput MAE."""
    if not overload_rows:
        return {}
    by_key = defaultdict(list)
    for r in overload_rows:
        if r["scenario"] == "none":
            by_key[(int(r["rate"]), r["label"])].append(r)
    if not by_key:
        return {}

    # Estimate baseline physical capacity under single-read load (`lb` at max offered rate)
    rates = sorted({k[0] for k in by_key})
    max_rate = rates[-1]
    lb_max = by_key.get((max_rate, "lb"), [])
    c_single = median(float(r["useful_reads_per_sec"]) for r in lb_max) if lb_max else max_rate

    # Under hedging contention, deeper physical queue increases aggregate raw replica IOPS
    # slightly via mq-deadline seek merging: mu_rep(A) = c_single * (1 + alpha * (A - 1))
    # Fit alpha across overloaded fixed/ratecap/early points where goodput < 0.98 * offered
    sat_pts = []
    for (rate, label), grp in by_key.items():
        gp = median(float(r["useful_reads_per_sec"]) for r in grp)
        rps = median(float(r["replicas_per_success"]) for r in grp)
        if gp < 0.98 * rate and rps > 1.05:
            sat_pts.append((rate, label, gp, rps))

    alpha = 0.40  # physical seek-merging factor under concurrent duplicates
    if sat_pts:
        alphas = [((gp * rps / c_single) - 1.0) / max(1e-6, (rps - 1.0)) for _, _, gp, rps in sat_pts]
        alpha = max(0.0, min(0.9, median(alphas)))

    predictions = []
    sq_err = 0.0
    tot_var = 0.0
    gps = [median(float(r["useful_reads_per_sec"]) for r in grp) for grp in by_key.values()]
    mean_gp = sum(gps) / len(gps)

    for (rate, label), grp in sorted(by_key.items()):
        obs_gp = median(float(r["useful_reads_per_sec"]) for r in grp)
        obs_rps = median(float(r["replicas_per_success"]) for r in grp)
        obs_p99 = median(float(r["p99_us"]) for r in grp) / 1000.0
        mu_rep = c_single * (1.0 + alpha * (obs_rps - 1.0))
        pred_gp = min(float(rate), mu_rep / max(1.0, obs_rps))
        err = pred_gp - obs_gp
        sq_err += err * err
        tot_var += (obs_gp - mean_gp) ** 2
        predictions.append({
            "rate": rate, "label": label,
            "obs_goodput": round(obs_gp, 1), "pred_goodput": round(pred_gp, 1),
            "obs_rep_suc": round(obs_rps, 3), "obs_p99_ms": round(obs_p99, 1),
            "collapse_threshold_rate": round(mu_rep / max(1.0, obs_rps), 1),
        })

    rmse = math.sqrt(sq_err / len(predictions)) if predictions else math.nan
    r2 = 1.0 - (sq_err / tot_var) if tot_var > 0 else math.nan
    return {
        "c_single_iops": round(c_single, 1),
        "seek_merge_alpha": round(alpha, 3),
        "goodput_rmse": round(rmse, 2),
        "goodput_r2": round(r2, 4),
        "predictions": predictions,
    }


def interp_frontier(pts, target_cost):
    """Piecewise-linear interpolation of p99_ms along sorted (rps, p99_ms, label) curve."""
    if not pts:
        return None
    ordered = sorted(pts, key=lambda x: x[0])
    if target_cost < ordered[0][0] - 1e-4 or target_cost > ordered[-1][0] + 1e-4:
        return None
    if target_cost <= ordered[0][0]:
        return ordered[0][1]
    if target_cost >= ordered[-1][0]:
        return ordered[-1][1]
    for i in range(len(ordered) - 1):
        x0, y0, _ = ordered[i]
        x1, y1, _ = ordered[i + 1]
        if x0 <= target_cost <= x1:
            if abs(x1 - x0) < 1e-9:
                return min(y0, y1)
            t = (target_cost - x0) / (x1 - x0)
            return y0 + t * (y1 - y0)
    return None


def matched_cost_summary(steady_rows, singler_rows=None, tol=0.02):
    """Build per-condition equal-cost comparisons within +-tol replicas/success
    and via piecewise-linear frontier interpolation."""
    by_cond = defaultdict(lambda: defaultdict(list))
    for r in steady_rows + (singler_rows or []):
        by_cond[(r["scenario"], int(r["rate"]))][r["label"]].append(r)

    report = {}
    for (scen, rate), lbl_map in sorted(by_cond.items()):
        med_stats = {}
        for lbl, grp in lbl_map.items():
            med_stats[lbl] = {
                "rps": median(float(x["replicas_per_success"]) for x in grp),
                "p99": bootstrap_median_ci([float(x["p99_us"]) / 1000.0 for x in grp]),
            }

        def curve(labels):
            pts = []
            for lb in labels:
                if lb in med_stats:
                    pts.append((med_stats[lb]["rps"], med_stats[lb]["p99"]["med"], lb))
            return sorted(pts)

        fix_curve = curve(["lb", "fix-d23", "fix-d17", "fix-d13", "fix-p90", "fix-p75"])
        rc_curve = curve(["lb", "ratecap-10", "ratecap-20", "ratecap-35"])
        sr_labels = ["singler-iter-10", "singler-iter-20", "singler-iter-35"]
        sr_curve = curve(["lb"] + sr_labels) if any(l in med_stats for l in sr_labels) else []

        # Nearest matched Fixed & SingleR point to RateCap(.20) and Bud(4,4) within +-tol
        direct_matches = {}
        for anchor in ("ratecap-20", "bud-4-4"):
            if anchor not in med_stats:
                continue
            c_anchor = med_stats[anchor]["rps"]
            candidates = {}
            for fam, f_lbls in (
                ("fixed", ["fix-p75", "fix-p90", "fix-d13", "fix-d17", "fix-d23"]),
                ("ratecap", ["ratecap-10", "ratecap-20", "ratecap-35"]),
                ("singler_iter", sr_labels),
                ("budget", ["bud-2-1", "bud-4-4"]),
                ("adaptive", ["adapt-13", "adapt-bud-4-4"]),
            ):
                within = [
                    (abs(med_stats[l]["rps"] - c_anchor), l)
                    for l in f_lbls if l in med_stats and abs(med_stats[l]["rps"] - c_anchor) <= tol
                ]
                if within:
                    _, best_l = min(within)
                    ci_diff = paired_pct_ci(lbl_map[best_l], lbl_map[anchor], "p99_us")
                    candidates[fam] = {
                        "label": best_l,
                        "rps": round(med_stats[best_l]["rps"], 4),
                        "p99_ms": round(med_stats[best_l]["p99"]["med"], 2),
                        "ci95": [round(med_stats[best_l]["p99"]["lo"], 2), round(med_stats[best_l]["p99"]["hi"], 2)],
                        "vs_anchor_paired_pct": {
                            "med": round(ci_diff["med"], 2),
                            "lo": round(ci_diff["lo"], 2),
                            "hi": round(ci_diff["hi"], 2),
                        },
                    }
            direct_matches[anchor] = {
                "anchor_rps": round(c_anchor, 4),
                "anchor_p99_ms": round(med_stats[anchor]["p99"]["med"], 2),
                "within_tol": candidates,
                "interp_fixed_p99_ms": round(interp_frontier(fix_curve, c_anchor), 2)
                if interp_frontier(fix_curve, c_anchor) is not None else None,
                "interp_ratecap_p99_ms": round(interp_frontier(rc_curve, c_anchor), 2)
                if interp_frontier(rc_curve, c_anchor) is not None else None,
                "interp_singler_p99_ms": round(interp_frontier(sr_curve, c_anchor), 2)
                if (sr_curve and interp_frontier(sr_curve, c_anchor) is not None) else None,
            }

        grid = {}
        for tgt in (1.10, 1.20):
            grid[f"{tgt:.2f}"] = {
                "fixed_p99_ms": round(interp_frontier(fix_curve, tgt), 2)
                if interp_frontier(fix_curve, tgt) is not None else None,
                "ratecap_p99_ms": round(interp_frontier(rc_curve, tgt), 2)
                if interp_frontier(rc_curve, tgt) is not None else None,
                "singler_p99_ms": round(interp_frontier(sr_curve, tgt), 2)
                if (sr_curve and interp_frontier(sr_curve, tgt) is not None) else None,
            }
        report[f"{scen}|{rate}"] = {"matches": direct_matches, "interpolated_grid": grid}
    return report


def summarize_suite(rows):
    grouped = defaultdict(list)
    for r in rows:
        grouped[(r["scenario"], int(r["rate"]), r["label"])].append(r)
    table = {}
    for (scen, rate, label), grp in sorted(grouped.items()):
        p99_ci = bootstrap_median_ci([float(x["p99_us"]) / 1000.0 for x in grp])
        p999_ci = bootstrap_median_ci([float(x["p999_us"]) / 1000.0 for x in grp])
        gp_ci = bootstrap_median_ci([float(x["useful_reads_per_sec"]) for x in grp])
        rps_ci = bootstrap_median_ci([float(x["replicas_per_success"]) for x in grp])
        lp99_ci = bootstrap_median_ci([float(x["losers_p99"]) for x in grp])
        table[f"{scen}|{rate}|{label}"] = {
            "repeats": len(grp),
            "p99_ms": p99_ci,
            "p999_ms": p999_ci,
            "goodput": gp_ci,
            "rep_per_suc": rps_ci,
            "losers_p99": lp99_ci,
            "peak_losers_max": max(int(x["peak_outstanding_losers"]) for x in grp),
        }
    return table


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--digest", type=Path, default=Path("results/conf-digest"))
    p.add_argument("--out-json", type=Path, default=Path("results/conf-digest/analysis_report.json"))
    args = p.parse_args()

    report = {"suites": {}, "analytic_model": {}, "matched_cost_h1": {}}
    steady_rows, singler_rows = [], []
    for name in ("conf-16g-steady", "conf-16g-overload", "conf-16g-stall",
                 "conf-16g-burst", "conf-16g-cancel", "conf-16g-rw70",
                 "conf-16g-trace", "conf-16g-ablation", "conf-16g-singler",
                 "conf-nvme", "conf-nvme-audit", "probe-cap-v1", "probe-stall-v1"):
        csv_p = args.digest / f"{name}-summary.csv"
        if csv_p.is_file():
            rows = read_summary(csv_p)
            report["suites"][name] = summarize_suite(rows)
            if name == "conf-16g-overload":
                report["analytic_model"] = fit_overload_analytic_model(rows)
            elif name == "conf-16g-steady":
                steady_rows = rows
            elif name == "conf-16g-singler":
                singler_rows = rows
    if steady_rows:
        report["matched_cost_h1"] = matched_cost_summary(steady_rows, singler_rows)

    args.out_json.parent.mkdir(parents=True, exist_ok=True)
    args.out_json.write_text(json.dumps(report, indent=2) + "\n")
    print(f"Wrote {args.out_json} covering suites={list(report['suites'].keys())}")
    if report["analytic_model"]:
        m = report["analytic_model"]
        print(f"Analytic model: c_single={m['c_single_iops']} IOPS, alpha={m['seek_merge_alpha']}, "
              f"goodput_RMSE={m['goodput_rmse']} reads/s, R2={m['goodput_r2']}")


if __name__ == "__main__":
    main()
