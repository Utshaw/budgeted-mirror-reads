#!/usr/bin/env python3
"""Aggregate raw Linux run logs into compact results/conf-digest/ artifacts
for reproducible paper figures, bootstrap CIs, and time-series recovery plots."""
import argparse
from collections import defaultdict
import csv
import json
import math
from pathlib import Path
import re
import shutil
from statistics import median

from tools import percentile, read_rows


def window_timeseries(runs_dir, case_prefix_filter=None, bin_s=1.0, max_s=20.0):
    """Aggregate 1s (or bin_s) latency, goodput, duplicate fraction, and active residual losers L(t)
    across all repeats of matching cases inside runs_dir."""
    if not runs_dir.is_dir():
        return []
    nbins = int(round(max_s / bin_s))
    bin_ns = int(round(bin_s * 1e9))
    groups = defaultdict(list)

    for cdir in sorted(runs_dir.iterdir()):
        if not cdir.is_dir():
            continue
        name = cdir.name
        if case_prefix_filter and not any(name.startswith(p) for p in case_prefix_filter):
            continue
        lpath = cdir / "run-logical.csv"
        if not lpath.is_file():
            continue
        m = re.match(r"^r(\d+)-(.+)-rep(\d+)-(.+)$", name)
        if not m:
            continue
        rate = int(m.group(1))
        scenario = m.group(2)
        repeat = int(m.group(3))
        label = m.group(4)
        groups[(rate, scenario, label)].append((repeat, lpath))

    out_rows = []
    for (rate, scenario, label), rep_list in sorted(groups.items()):
        # Per (repeat, bin_idx) collect stats
        per_rep_bins = {b: [] for b in range(nbins)}
        for repeat, lpath in rep_list:
            rows = read_rows(lpath)
            if not rows:
                continue
            lat_bins = [[] for _ in range(nbins)]
            dup_bins = [0] * nbins
            cnt_bins = [0] * nbins
            done_bins = [0] * nbins
            loser_events = []

            t_start0 = rows[0]["start_ns"]
            for r in rows:
                b = min(nbins - 1, max(0, (r["start_ns"] - t_start0) // bin_ns))
                cnt_bins[b] += 1
                if not r.get("is_write", 0) and r["issued"] == 2:
                    dup_bins[b] += 1
                if r["winner"] >= 0:
                    lat_bins[b].append((r["end_ns"] - r["start_ns"]) / 1000.0)
                    db = (r["end_ns"] - t_start0) // bin_ns
                    if 0 <= db < nbins:
                        done_bins[db] += 1
                    if not r.get("is_write", 0) and r["issued"] == 2 and r["drained_ns"] > r["end_ns"]:
                        loser_events.append((r["end_ns"] - t_start0, 1))
                        loser_events.append((r["drained_ns"] - t_start0, -1))

            # Time-weighted L_mean and L_max per bin
            loser_events.sort()
            l_mean = [0.0] * nbins
            l_max = [0] * nbins
            ev_idx = 0
            cur_l = 0
            for b in range(nbins):
                lo_t = b * bin_ns
                hi_t = (b + 1) * bin_ns
                while ev_idx < len(loser_events) and loser_events[ev_idx][0] < lo_t:
                    cur_l += loser_events[ev_idx][1]
                    ev_idx += 1
                area = 0
                prev_t = lo_t
                mx = cur_l
                while ev_idx < len(loser_events) and loser_events[ev_idx][0] < hi_t:
                    ev_t, delta = loser_events[ev_idx]
                    if ev_t > prev_t:
                        area += cur_l * (ev_t - prev_t)
                        prev_t = ev_t
                    cur_l += delta
                    mx = max(mx, cur_l)
                    ev_idx += 1
                if hi_t > prev_t:
                    area += cur_l * (hi_t - prev_t)
                l_mean[b] = area / bin_ns
                l_max[b] = mx

            for b in range(nbins):
                if cnt_bins[b] == 0 and done_bins[b] == 0:
                    continue
                p95 = percentile(lat_bins[b], 0.95) if lat_bins[b] else math.nan
                p99 = percentile(lat_bins[b], 0.99) if lat_bins[b] else math.nan
                per_rep_bins[b].append({
                    "p95_us": p95,
                    "p99_us": p99,
                    "goodput": done_bins[b] / bin_s,
                    "dup_frac": dup_bins[b] / cnt_bins[b] if cnt_bins[b] else 0.0,
                    "l_mean": l_mean[b],
                    "l_max": l_max[b],
                })

        for b in range(nbins):
            items = per_rep_bins[b]
            if not items:
                continue
            valid_p95 = [x["p95_us"] for x in items if not math.isnan(x["p95_us"])]
            valid_p99 = [x["p99_us"] for x in items if not math.isnan(x["p99_us"])]
            out_rows.append({
                "rate": rate,
                "scenario": scenario,
                "label": label,
                "bin_idx": b,
                "t_mid_s": (b + 0.5) * bin_s,
                "repeats": len(items),
                "p95_med_ms": median(valid_p95) / 1000.0 if valid_p95 else math.nan,
                "p95_min_ms": min(valid_p95) / 1000.0 if valid_p95 else math.nan,
                "p95_max_ms": max(valid_p95) / 1000.0 if valid_p95 else math.nan,
                "p99_med_ms": median(valid_p99) / 1000.0 if valid_p99 else math.nan,
                "goodput_med": median(x["goodput"] for x in items),
                "dup_frac_med": median(x["dup_frac"] for x in items),
                "l_mean_med": median(x["l_mean"] for x in items),
                "l_max_max": max(x["l_max"] for x in items),
            })
    return out_rows


def write_csv(path, rows):
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys(), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--results-root", type=Path, default=Path("results"))
    p.add_argument("--out", type=Path, default=Path("results/conf-digest"))
    args = p.parse_args()

    out = args.out
    out.mkdir(parents=True, exist_ok=True)

    # 1. Copy compact metadata, calibration, and summary.csv files
    copy_items = [
        ("phase1-diagnostics.json", "phase1-diagnostics.json"),
        ("cancel-async-check.txt", "cancel-async-check.txt"),
        ("cal-16g/calibration/summary.json", "cal-16g-summary.json"),
        ("cal-16g/calibration/cap-paced-mod-logical.csv", "cal-16g-paced-mod-logical.csv"),
        ("conf-nvme/calibration/summary.json", "cal-nvme-summary.json"),
    ]
    for src_rel, dst_rel in copy_items:
        src = args.results_root / src_rel
        if src.is_file():
            shutil.copy2(src, out / dst_rel)

    suites = (
        "probe-cap-v1", "probe-stall-v1", "conf-nvme",
        "conf-16g-overload", "conf-16g-stall", "conf-16g-burst",
        "conf-16g-cancel", "conf-16g-steady", "conf-16g-rw70", "conf-16g-trace",
    )
    copied_suites = []
    for s in suites:
        s_csv = args.results_root / s / "summary.csv"
        if s_csv.is_file():
            shutil.copy2(s_csv, out / f"{s}-summary.csv")
            copied_suites.append(s)

    # 2. Extract compact time-series trajectories for stall-recovery, burst, and overload collapse
    stall_ts = window_timeseries(args.results_root / "conf-16g-stall" / "runs", bin_s=1.0, max_s=20.0)
    write_csv(out / "stall-timeseries.csv", stall_ts)

    burst_ts = window_timeseries(args.results_root / "conf-16g-burst" / "runs", bin_s=0.5, max_s=15.0)
    write_csv(out / "burst-timeseries.csv", burst_ts)

    ov_ts = window_timeseries(args.results_root / "conf-16g-overload" / "runs", bin_s=1.0, max_s=20.0)
    write_csv(out / "overload-timeseries.csv", ov_ts)

    print(f"Exported digest to {out}: suites={copied_suites}, "
          f"stall_ts={len(stall_ts)}, burst_ts={len(burst_ts)}, ov_ts={len(ov_ts)}")


if __name__ == "__main__":
    main()
