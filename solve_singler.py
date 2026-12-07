#!/usr/bin/env python3
"""Solve optimal SingleR (Kaler et al., SPAA '17) delayed probabilistic reissue (d*, q*)
over empirical primary read latency logs subject to extra-load budget beta."""
import argparse
import bisect
import math
from pathlib import Path
from tools import read_rows


def survival(sorted_samples, x):
    """P(X > x) over sorted latency sample list."""
    idx = bisect.bisect_right(sorted_samples, x)
    return 1.0 - idx / len(sorted_samples)


def singler_quantile(sorted_samples, d, q, target_pct):
    """Smallest t where P(min(X, d + Y) | reissue(q) > t) <= 1 - target_pct."""
    limit = 1.0 - target_pct
    if survival(sorted_samples, d) <= limit:
        # Tail quantile already <= d, unaffected by hedging past d
        rank = max(0, min(len(sorted_samples) - 1, math.ceil(len(sorted_samples) * target_pct) - 1))
        return float(sorted_samples[rank])
    lo, hi = d, float(sorted_samples[-1])
    for t in sorted_samples:
        if t <= d:
            continue
        sx = survival(sorted_samples, t)
        sy = survival(sorted_samples, t - d)
        tail = sx * ((1.0 - q) + q * sy)
        if tail <= limit:
            hi = float(t)
            break
        lo = float(t)
    # Linear refine on grid between lo and hi (1000 steps = sub-percent us accuracy)
    best = hi
    for step in range(1, 200):
        t = lo + (hi - lo) * step / 200.0
        sx = survival(sorted_samples, t)
        sy = survival(sorted_samples, t - d)
        if sx * ((1.0 - q) + q * sy) <= limit:
            best = t
            break
    return best


def solve_singler(samples_us, budget_beta, target_pct=0.99):
    """Find (d_us, q, predicted_quantile_us, predicted_extra_load) minimizing target_pct."""
    ordered = sorted(samples_us)
    if not ordered:
        raise ValueError("empty sample list")
    if budget_beta <= 0.0:
        rank = min(len(ordered) - 1, math.ceil(len(ordered) * target_pct) - 1)
        return math.ceil(ordered[-1]) + 1, 0.0, float(ordered[rank]), 0.0

    # Candidate delays sampled across empirical quantiles [0.05 .. 0.995] + fixed grid
    n = len(ordered)
    cand_indices = sorted({min(n - 1, max(0, int(n * f))) for f in [i / 200.0 for i in range(1, 200)]})
    candidates = sorted({round(ordered[i]) for i in cand_indices} | {0, 1000, 2000, 4000, 6000, 8000, 10000, 12000, 15000})

    best = None
    for d in candidates:
        s_d = survival(ordered, d)
        if s_d <= 1e-9:
            q = 0.0
            actual_extra = 0.0
        else:
            q = min(1.0, budget_beta / s_d)
            actual_extra = q * s_d
        q_val = singler_quantile(ordered, float(d), q, target_pct)
        key = (round(q_val, 3), actual_extra, d)
        if best is None or key < best[0]:
            best = (key, int(d), q, q_val, actual_extra)

    _, opt_d, opt_q, pred_q, pred_extra = best
    return opt_d, opt_q, pred_q, pred_extra


def load_samples_us(paths):
    samples = []
    for path in paths:
        for row in read_rows(path):
            if not row.get("is_write", 0) and row["winner"] >= 0:
                samples.append((row["end_ns"] - row["start_ns"]) / 1000.0)
    return samples


def load_primary_samples_us(prefixes):
    """Load attempt=1 primary read latencies from prefix-replica.csv (unbiased by hedges)."""
    samples = []
    for prefix in prefixes:
        read_ids = {
            row["id"] for row in read_rows(Path(f"{prefix}-logical.csv"))
            if not row.get("is_write", 0)
        }
        for row in read_rows(Path(f"{prefix}-replica.csv")):
            if (row["id"] in read_ids and row["attempt"] == 1
                    and row["valid"] and not row.get("canceled", 0)):
                samples.append((row["end_ns"] - row["start_ns"]) / 1000.0)
    return samples


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("logical_csvs", type=Path, nargs="+")
    p.add_argument("--budget", type=float, nargs="+", default=[0.05, 0.10, 0.15, 0.25, 0.40])
    p.add_argument("--quantile", type=float, default=0.99)
    args = p.parse_args()
    samples = load_samples_us(args.logical_csvs)
    print(f"Loaded {len(samples)} valid samples (p50={sorted(samples)[len(samples)//2]:.1f} us, "
          f"p99={sorted(samples)[min(len(samples)-1, math.ceil(len(samples)*0.99)-1)]:.1f} us)")
    for beta in args.budget:
        d, q, pred, extra = solve_singler(samples, beta, args.quantile)
        print(f"beta={beta:.3f} -> d*={d} us, q*={q:.4f}, pred_p{int(args.quantile*100)}={pred:.1f} us, "
              f"pred_extra={extra:.4f}  (--mode single-r --delay {d} --hedge-prob {q:.4f})")


if __name__ == "__main__":
    main()
