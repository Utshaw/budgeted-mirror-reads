#!/usr/bin/env python3
"""Conference study orchestrator (Phases 1-3):
Supports calibrate, capacity-probe, steady (all Phase 2 baselines), overload,
burst, stall-recovery, rw70, cancel, trace replay, and nvme contrast."""
import argparse
from collections import defaultdict
from contextlib import ExitStack
import csv
import hashlib
import json
import mmap
import os
from pathlib import Path
import random
import shutil
import signal
from statistics import median
import subprocess
import threading
import time

from solve_singler import load_primary_samples_us, load_samples_us, solve_singler
from tools import BLOCK, generate_locality_trace, percentile, read_rows, require, run, summarize


class TimedNoise:
    """Direct-I/O background noise worker that can activate and deactivate in scheduled windows."""

    def __init__(self, path, depth, seed, delay_start_s=0.0, stop_after_s=None):
        self.path = path
        self.depth = depth
        self.seed = seed
        self.delay_start_s = delay_start_s
        self.stop_after_s = stop_after_s
        self.start_gate = threading.Event()
        self.stop = threading.Event()
        self.ready = threading.Barrier(depth + 1)
        self.records = [{} for _ in range(depth)]
        self.threads = [threading.Thread(target=self.work, args=(i,), daemon=True)
                        for i in range(depth)]
        self._stop_timer = None

    def work(self, index):
        record = self.records[index]
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_DIRECT)
            try:
                blocks = os.fstat(fd).st_size // BLOCK
                rng = random.Random(self.seed + index)
                with mmap.mmap(-1, BLOCK) as buf:
                    self.ready.wait(timeout=5)
                    self.start_gate.wait()
                    if self.stop.is_set():
                        return
                    record["first_issue_ns"] = time.monotonic_ns()
                    done = 0
                    while not self.stop.is_set():
                        require(os.preadv(fd, [buf], rng.randrange(blocks) * BLOCK) == BLOCK,
                                f"short noise read from {self.path}")
                        done += 1
                    record.update(reads=done, end_ns=time.monotonic_ns())
            finally:
                os.close(fd)
        except Exception as exc:
            record["error"] = f"{type(exc).__name__}: {exc}"
            self.ready.abort()

    def activate(self, origin_ns):
        if self.delay_start_s > 0.0:
            target = origin_ns + int(self.delay_start_s * 1e9)
            time.sleep(max(0.0, (target - time.monotonic_ns()) / 1e9))
        self.start_gate.set()
        if self.stop_after_s is not None:
            self._stop_timer = threading.Timer(max(0.0, self.stop_after_s), self.stop.set)
            self._stop_timer.daemon = True
            self._stop_timer.start()

    def __enter__(self):
        for t in self.threads:
            t.start()
        self.ready.wait(timeout=5)
        if self.delay_start_s <= 0.0 and self.stop_after_s is None:
            self.start_gate.set()
        return self

    def __exit__(self, *_):
        if self._stop_timer is not None:
            self._stop_timer.cancel()
        self.stop.set()
        self.start_gate.set()
        for t in self.threads:
            t.join()

    def check(self):
        require(all(row.get("reads", 0) > 0 and "error" not in row for row in self.records),
                f"noise worker error on {self.path}: {self.records}")


def measured_case(args, prefix, cfg, count, rate, scenario):
    mode = cfg["mode"]
    delay = cfg["delay_us"]
    cap = cfg["permits"]
    thresh = cfg["threshold"]
    extra_args = list(cfg.get("extra_args", []))
    if args.warmup_reads and "--warmup-reads" not in extra_args:
        extra_args += ["--warmup-reads", str(args.warmup_reads)]

    noises = []
    origin = None
    output = ""
    with ExitStack() as stack:
        noise_depth = cfg.get("noise_depth", args.noise_depth)
        if scenario in ("a", "both"):
            noises.append(stack.enter_context(TimedNoise(args.noise_a, noise_depth, args.seed + 1000)))
        if scenario == "both":
            noises.append(stack.enter_context(TimedNoise(args.noise_b, noise_depth, args.seed + 2000)))
        elif scenario == "transition":
            noises.append(stack.enter_context(TimedNoise(args.noise_a, noise_depth, args.seed + 1000)))
            noises.append(stack.enter_context(TimedNoise(
                args.noise_b, noise_depth, args.seed + 2000, delay_start_s=args.seconds * 0.5)))
        elif scenario == "stall-burst":
            win = args.seconds * 0.30
            burst_d = max(noise_depth, 4)
            noises.append(stack.enter_context(TimedNoise(
                args.noise_a, burst_d, args.seed + 3000,
                delay_start_s=args.seconds * 0.30, stop_after_s=win)))
            noises.append(stack.enter_context(TimedNoise(
                args.noise_b, burst_d, args.seed + 4000,
                delay_start_s=args.seconds * 0.30, stop_after_s=win)))

        if any(n.delay_start_s <= 0.0 and n.stop_after_s is None for n in noises):
            time.sleep(0.2)

        with run(args.binary, args.a, args.b, prefix, mode, count, cfg.get("depth", args.depth),
                 delay, cap, thresh, args.seed, rate=rate, extra_args=extra_args) as proc:
            try:
                header = proc.stdout.readline()
                require(header.startswith("Origin monotonic ns: "), f"engine failed to start: {header}")
                origin = int(header.split(": ")[1])
                activators = []
                for n in noises:
                    if n.delay_start_s > 0.0 or n.stop_after_s is not None:
                        t = threading.Thread(target=n.activate, args=(origin,), daemon=True)
                        t.start()
                        activators.append(t)
                output, _ = proc.communicate(timeout=max(180, int(args.seconds * 20)))
                for t in activators:
                    t.join(timeout=5)
                require(proc.returncode == 0, f"engine exit {proc.returncode}: {output}")
            finally:
                if proc.poll() is None:
                    proc.send_signal(signal.SIGINT)
                    proc.wait(timeout=15)

    for n in noises:
        n.check()
    stats_line = ""
    for ln in output.splitlines():
        if ln.startswith("Policy stats: "):
            stats_line = ln[len("Policy stats: "):]

    summary = summarize(prefix)
    Path(f"{prefix}-environment.json").write_text(json.dumps({
        "origin_monotonic_ns": origin,
        "policy_stats": stats_line,
        "background": [{"file": str(n.path), "workers": n.records} for n in noises],
    }, indent=2) + "\n")
    return summary, stats_line


def make_cfg(name, mode, delay_us=0, permits=0, threshold=0, extra_args=None, depth=None):
    return {
        "name": name,
        "mode": mode,
        "delay_us": delay_us,
        "permits": permits,
        "threshold": threshold,
        "extra_args": list(extra_args or []),
        **({"depth": depth} if depth is not None else {}),
    }


def write_csv(path, rows):
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=rows[0].keys(), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)


def print_summary_table(rows):
    if not rows:
        return
    grouped = defaultdict(list)
    for r in rows:
        grouped[(r["scenario"], int(r["rate"]), r["label"])].append(r)
    print("\n=== SUITE SUMMARY (medians across repeats) ===")
    print(f"{'Scenario':<12} {'Rate':>6} {'Policy':<18} {'p99(ms)':>8} {'p999(ms)':>9} "
          f"{'Goodput':>8} {'Rep/Suc':>8} {'PeakL':>6} {'L_p99':>6}")
    for (scen, rate, label), grp in sorted(grouped.items()):
        p99 = median(float(x["p99_us"]) for x in grp) / 1000.0
        p999 = median(float(x["p999_us"]) for x in grp) / 1000.0
        gp = median(float(x["useful_reads_per_sec"]) for x in grp)
        rps = median(float(x["replicas_per_success"]) for x in grp)
        pk = max(int(x["peak_outstanding_losers"]) for x in grp)
        lp99 = median(float(x["losers_p99"]) for x in grp)
        print(f"{scen:<12} {rate:>6} {label:<18} {p99:>8.2f} {p999:>9.2f} "
              f"{gp:>8.1f} {rps:>8.3f} {pk:>6} {lp99:>6.1f}")


def run_calibration(args, cal_dir):
    cal_dir.mkdir(parents=True, exist_ok=True)
    cap_stats = {}
    is_nvme = args.suite in ("nvme", "nvme-audit")
    cap_count = 25000 if is_nvme else 1500
    for m in ("disk-a", "disk-b", "less-busy"):
        pre = cal_dir / f"cap-{m}"
        if args.resume and Path(f"{pre}-environment.json").is_file():
            res = summarize(pre)
        else:
            res, _ = measured_case(args, pre, make_cfg(f"cap-{m}", m), cap_count, 0, "none")
        cap_stats[m] = res["useful_reads_per_sec"]
    cmax = round(cap_stats["less-busy"])
    mod_r = max(20, round(cmax * 0.60))
    p90_pre = cal_dir / "cap-paced-mod"
    p_count = min(30000, round(mod_r * 3.0)) if is_nvme else round(mod_r * 8.0)
    if not (args.resume and Path(f"{p90_pre}-environment.json").is_file()):
        measured_case(args, p90_pre, make_cfg("cap-paced-mod", "less-busy"), p_count, mod_r, "none")
    samples = load_samples_us([Path(f"{p90_pre}-logical.csv")])
    p50 = round(percentile(samples, 0.50))
    p75 = round(percentile(samples, 0.75))
    p90 = round(percentile(samples, 0.90))
    p95 = round(percentile(samples, 0.95))

    singler = {}
    for beta in (0.10, 0.15, 0.20, 0.30, 0.35):
        d_opt, q_opt, pred, _ = solve_singler(samples, beta, 0.99)
        singler[f"{beta:.2f}"] = {"d_us": d_opt, "q": round(q_opt, 4), "pred_p99_us": round(pred, 1)}

    info = {
        "disk_a_iops": round(cap_stats["disk-a"], 2),
        "disk_b_iops": round(cap_stats["disk-b"], 2),
        "combined_lb_iops": cmax,
        "paced_mod_rate": mod_r,
        "p50_us": p50,
        "p75_us": p75,
        "p90_us": p90,
        "p95_us": p95,
        "singler": singler,
    }
    (cal_dir / "summary.json").write_text(json.dumps(info, indent=2) + "\n")
    print(f"CALIBRATION_SUMMARY: {json.dumps(info)}", flush=True)
    return info


def run_iterative_singler(args, cal_dir, rates, scenarios):
    """Calibrate SingleR (d*, q*) iteratively at each evaluation (scenario, rate)
    so realized extra load matches budget beta within +-0.015."""
    cache_p = cal_dir / "singler-iter-calibration.json"
    if args.resume and cache_p.is_file():
        return json.loads(cache_p.read_text())

    cal_secs = min(float(args.seconds), 10.0)
    results = {}
    for rate in rates:
        cal_count = round(rate * cal_secs)
        for scen in scenarios:
            lb_prefixes = []
            for rep in range(3):
                pre = cal_dir / f"sr-{scen}-r{rate}-lb-{rep}"
                if not (args.resume and Path(f"{pre}-environment.json").is_file()):
                    measured_case(args, pre, make_cfg("lb", "less-busy"), cal_count, rate, scen)
                lb_prefixes.append(pre)
            base_samples = load_primary_samples_us(lb_prefixes)
            scen_key = f"{scen}|{rate}"
            results[scen_key] = {}

            for beta in (0.10, 0.20, 0.35):
                d_us, q_val, _, _ = solve_singler(base_samples, beta, 0.99)
                d_lo, d_hi = None, None
                best = (1e9, d_us, q_val, 0.0, 0)
                for it in range(4):
                    it_prefixes, extras = [], []
                    cfg = make_cfg(f"singler-b{int(beta*100)}", "single-r", d_us, 0, 0,
                                   ["--hedge-prob", f"{q_val:.4f}"])
                    for rep in range(2):
                        pre = cal_dir / f"sr-{scen}-r{rate}-b{int(beta*100)}-it{it}-r{rep}"
                        if args.resume and Path(f"{pre}-environment.json").is_file():
                            m = summarize(pre)
                        else:
                            m, _ = measured_case(args, pre, cfg, cal_count, rate, scen)
                        it_prefixes.append(pre)
                        extras.append(m["replicas_per_success"] - 1.0)
                    realized = median(extras)
                    err = abs(realized - beta)
                    if err < best[0]:
                        best = (err, d_us, q_val, realized, it + 1)
                    print(f"SingleR-iter [{scen_key} beta={beta:.2f} it={it}]: "
                          f"d={d_us}us q={q_val:.4f} -> realized_extra={realized:.4f}", flush=True)
                    if err <= 0.015:
                        break
                    pri_samples = load_primary_samples_us(it_prefixes)
                    d_sol, q_sol, _, _ = solve_singler(pri_samples, beta, 0.99)
                    if realized > beta:
                        d_lo = d_us if d_lo is None else max(d_lo, d_us)
                    else:
                        d_hi = d_us if d_hi is None else min(d_hi, d_us)
                    if d_lo is not None and d_hi is not None:
                        d_us = d_sol if (d_lo < d_sol < d_hi) else (d_lo + d_hi) // 2
                        q_val = q_sol
                    elif realized > beta:
                        step_up = round(d_us * (1.0 + 0.5 * (realized - beta) / max(0.05, beta)))
                        d_us = max(d_sol, step_up, d_us + 200)
                        q_val = q_sol
                    else:
                        step_dn = max(100, round(d_us * 0.85))
                        d_us = min(d_sol, step_dn) if d_sol < d_us else step_dn
                        q_val = q_sol

                lbl = f"singler-iter-{int(round(beta * 100))}"
                results[scen_key][lbl] = {
                    "beta": beta, "d_us": int(best[1]), "q": round(float(best[2]), 4),
                    "cal_realized_extra": round(float(best[3]), 4), "iters": int(best[4]),
                }
    cache_p.write_text(json.dumps(results, indent=2) + "\n")
    return results


def suite_plan(args, cal=None):
    cmax = cal["combined_lb_iops"] if cal else args.base_rate
    p75 = cal["p75_us"] if cal else max(100, round(args.p90_us * 0.80))
    p90 = cal["p90_us"] if cal else args.p90_us
    p95 = cal["p95_us"] if cal else round(args.p90_us * 1.15)
    d13 = round(p90 * 1.30)
    d17 = round(p90 * 1.70)
    d23 = round(p90 * 2.30)
    sr_map = (cal or {}).get("singler", {})

    def sr_cfg(beta, label):
        key = f"{beta:.2f}"
        if key in sr_map:
            return make_cfg(label, "single-r", sr_map[key]["d_us"], 0, 0,
                            ["--hedge-prob", f"{sr_map[key]['q']:.4f}"])
        return make_cfg(label, "single-r", p90, 0, 0, ["--hedge-prob", f"{min(1.0, beta * 2.5):.4f}"])

    if args.suite == "calibrate":
        return [], [], []
    if args.suite == "capacity-probe":
        rates = args.rates or [max(20, round(cmax * f)) for f in (0.55, 0.85, 1.05)]
        scenarios = ["none", "a"]
        configs = [
            make_cfg("lb", "less-busy"),
            make_cfg("fix-p90", "fixed", p90),
            make_cfg("fix-16ms", "fixed", d17),
            make_cfg("bud-2-1", "budget", p90, 2, 1),
            make_cfg("bud-4-4", "budget", d13, 4, 4),
            make_cfg("early-4-0", "budget-early", p90, 4, 0),
            make_cfg("ratecap-20", "rate-cap", p90, 0, 0, ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
        ]
    elif args.suite == "steady":
        rates = args.rates or [round(cmax * 0.40), round(cmax * 0.72)]
        scenarios = ["none", "a", "both"]
        configs = [
            make_cfg("rr", "round-robin"),
            make_cfg("lb", "less-busy"),
            make_cfg("fix-p75", "fixed", p75),
            make_cfg("fix-p90", "fixed", p90),
            make_cfg("fix-d13", "fixed", d13),
            make_cfg("fix-d17", "fixed", d17),
            make_cfg("fix-d23", "fixed", d23),
            sr_cfg(0.10, "singler-10"),
            sr_cfg(0.20, "singler-20"),
            sr_cfg(0.35, "singler-35"),
            make_cfg("ratecap-10", "rate-cap", p90, 0, 0, ["--extra-load", "0.10", "--rate-cap-burst", "10"]),
            make_cfg("ratecap-20", "rate-cap", p90, 0, 0, ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
            make_cfg("ratecap-35", "rate-cap", p90, 0, 0, ["--extra-load", "0.35", "--rate-cap-burst", "10"]),
            make_cfg("bud-2-1", "budget", p90, 2, 1),
            make_cfg("bud-4-4", "budget", d13, 4, 4),
            make_cfg("adapt-13", "adaptive", p90, 0, 0,
                     ["--adapt-quantile", "0.90", "--adapt-mult", "1.30", "--adapt-min-us", "500"]),
            make_cfg("adapt-bud-4-4", "adaptive-budget", p90, 4, 4,
                     ["--adapt-quantile", "0.90", "--adapt-mult", "1.30", "--adapt-min-us", "500"]),
        ]
    elif args.suite == "overload":
        rates = args.rates or [max(20, round(cmax * f)) for f in (0.45, 0.75, 0.92, 1.06)]
        scenarios = ["none", "a"]
        configs = [
            make_cfg("lb", "less-busy"),
            make_cfg("fix-p90", "fixed", p90),
            make_cfg("fix-d17", "fixed", d17),
            make_cfg("fix-cancel", "fixed-cancel", p90),
            make_cfg("bud-2-1", "budget", p90, 2, 1),
            make_cfg("bud-4-4", "budget", d13, 4, 4),
            make_cfg("early-4-0", "budget-early", p90, 4, 0),
            make_cfg("ratecap-20", "rate-cap", p90, 0, 0, ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
            make_cfg("adapt-bud-4-4", "adaptive-budget", p90, 4, 4,
                     ["--adapt-quantile", "0.90", "--adapt-mult", "1.30", "--adapt-min-us", "500"]),
        ]
    elif args.suite == "burst":
        rates = args.rates or [round(cmax * 0.65)]
        scenarios = ["none", "a"]
        burst_args = ["--arrival", "burst", "--burst-rate", str(round(cmax * 1.4)),
                      "--burst-ms", "1500", "--burst-period-ms", "5000"]
        configs = [
            make_cfg("lb-burst", "less-busy", extra_args=burst_args),
            make_cfg("fix-p90-burst", "fixed", p90, extra_args=burst_args),
            make_cfg("fix-d17-burst", "fixed", d17, extra_args=burst_args),
            make_cfg("bud-2-1-burst", "budget", p90, 2, 1, extra_args=burst_args),
            make_cfg("bud-4-4-burst", "budget", d13, 4, 4, extra_args=burst_args),
            make_cfg("early-4-0-burst", "budget-early", p90, 4, 0, extra_args=burst_args),
            make_cfg("ratecap-20-burst", "rate-cap", p90, 0, 0,
                     extra_args=burst_args + ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
        ]
    elif args.suite == "stall-recovery":
        rates = args.rates or [round(cmax * 0.85)]
        scenarios = ["stall-burst"]
        configs = [
            make_cfg("lb", "less-busy"),
            make_cfg("fix-p90", "fixed", p90),
            make_cfg("fix-d17", "fixed", d17),
            make_cfg("bud-2-0", "budget", p90, 2, 0),
            make_cfg("bud-4-4", "budget", d13, 4, 4),
            make_cfg("early-2-0", "budget-early", p90, 2, 0),
            make_cfg("ratecap-20", "rate-cap", p90, 0, 0, ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
            make_cfg("adapt-bud-4-4", "adaptive-budget", p90, 4, 4,
                     ["--adapt-quantile", "0.90", "--adapt-mult", "1.30", "--adapt-min-us", "500"]),
        ]
    elif args.suite == "rw70":
        rates = args.rates or [round(cmax * 0.40), round(cmax * 0.72)]
        scenarios = ["none", "a"]
        rw_args = ["--write-pct", "30"]
        configs = [
            make_cfg("lb-rw", "less-busy", extra_args=rw_args),
            make_cfg("fix-p90-rw", "fixed", p90, extra_args=rw_args),
            make_cfg("fix-d17-rw", "fixed", d17, extra_args=rw_args),
            make_cfg("bud-2-1-rw", "budget", p90, 2, 1, extra_args=rw_args),
            make_cfg("bud-4-4-rw", "budget", d13, 4, 4, extra_args=rw_args),
            make_cfg("ratecap-20-rw", "rate-cap", p90, 0, 0,
                     extra_args=rw_args + ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
        ]
    elif args.suite == "cancel":
        rates = args.rates or [round(cmax * 0.75)]
        scenarios = ["a", "both"]
        configs = [
            make_cfg("fix-nocancel", "fixed", p90),
            make_cfg("fix-cancel", "fixed-cancel", p90),
            make_cfg("fix-async-cancel", "fixed-cancel", p90, extra_args=["--force-async"]),
            make_cfg("bud-nocancel", "budget", p90, 4, 4),
            make_cfg("bud-cancel", "budget-cancel", p90, 4, 4),
        ]
    elif args.suite == "trace":
        rates = args.rates or [round(cmax * 0.72)]
        scenarios = ["none", "a"]
        configs = [
            make_cfg("lb-tr", "less-busy"),
            make_cfg("fix-p90-tr", "fixed", p90),
            make_cfg("fix-d17-tr", "fixed", d17),
            make_cfg("bud-4-4-tr", "budget", d13, 4, 4),
            make_cfg("ratecap-20-tr", "rate-cap", p90, 0, 0, ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
            make_cfg("adapt-bud-tr", "adaptive-budget", p90, 4, 4,
                     ["--adapt-quantile", "0.90", "--adapt-mult", "1.30", "--adapt-min-us", "500"]),
        ]
    elif args.suite == "ablation":
        rates = args.rates or [round(cmax * 0.92), round(cmax * 1.06)]
        scenarios = args.scenarios or ["none"]
        configs = [
            make_cfg("lb", "less-busy"),
            make_cfg("fix-p90", "fixed", p90),
            make_cfg("fix-d13", "fixed", d13),
            make_cfg("bud-4-4-p90", "budget", p90, 4, 4),
            make_cfg("early-4-4-p90", "budget-early", p90, 4, 4),
            make_cfg("bud-4-0-p90", "budget", p90, 4, 0),
            make_cfg("early-4-0-p90", "budget-early", p90, 4, 0),
            make_cfg("t-only-4-p90", "budget", p90, 4096, 4),
            make_cfg("bud-4-4-d13", "budget", d13, 4, 4),
            make_cfg("early-4-4-d13", "budget-early", d13, 4, 4),
            make_cfg("bud-4-0-d13", "budget", d13, 4, 0),
            make_cfg("early-4-0-d13", "budget-early", d13, 4, 0),
            make_cfg("t-only-4-d13", "budget", d13, 4096, 4),
        ]
    elif args.suite == "nvme-audit":
        rates = args.rates or [round(cmax * 0.65), round(cmax * 0.98)]
        scenarios = args.scenarios or ["none", "a"]
        configs = [
            make_cfg("lb-nvme", "less-busy"),
            make_cfg("fix-p90-nvme", "fixed", max(50, p90)),
            make_cfg("fix-d13-nvme", "fixed", max(50, d13)),
            make_cfg("bud-4-4-nvme", "budget", max(50, d13), 4, 4),
            make_cfg("early-4-4-nvme", "budget-early", max(50, d13), 4, 4),
            make_cfg("t-only-4-nvme", "budget", max(50, d13), 4096, 4),
            make_cfg("ratecap-20-nvme", "rate-cap", max(50, p90), 0, 0,
                     ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
        ]
    elif args.suite == "singler-audit":
        rates = args.rates or [round(cmax * 0.40), round(cmax * 0.72)]
        scenarios = args.scenarios or ["a", "both"]
        configs = [
            sr_cfg(0.10, "singler-iter-10"),
            sr_cfg(0.20, "singler-iter-20"),
            sr_cfg(0.35, "singler-iter-35"),
        ]
    else:  # nvme contrast
        rates = args.rates or [round(cmax * 0.65), round(cmax * 0.98)]
        scenarios = ["none", "a"]
        configs = [
            make_cfg("lb-nvme", "less-busy"),
            make_cfg("fix-p90-nvme", "fixed", max(50, p90)),
            make_cfg("fix-async-can", "fixed-cancel", max(50, p90), extra_args=["--force-async"]),
            make_cfg("bud-4-4-nvme", "budget", max(50, d13), 4, 4),
            make_cfg("early-4-0-nvme", "budget-early", max(50, p90), 4, 0),
            make_cfg("ratecap-20-nvme", "rate-cap", max(50, p90), 0, 0,
                     ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
        ]
    return rates, scenarios, configs


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for path in ("a", "b", "noise_a", "noise_b", "output"):
        p.add_argument(path, type=Path)
    p.add_argument("--binary", type=Path, default=Path("./mirror"))
    p.add_argument("--suite", choices=(
        "calibrate", "capacity-probe", "steady", "overload", "burst",
        "stall-recovery", "rw70", "cancel", "trace", "nvme",
        "ablation", "nvme-audit", "singler-audit"
    ), required=True)
    p.add_argument("--cal-json", type=Path, default=None, help="Calibration summary.json to lock rates/delays")
    p.add_argument("--seconds", type=float, default=None)
    p.add_argument("--repeats", type=int, default=None)
    p.add_argument("--depth", type=int, default=16)
    p.add_argument("--noise-depth", type=int, default=2)
    p.add_argument("--warmup-reads", type=int, default=None)
    p.add_argument("--seed", type=int, default=720)
    p.add_argument("--base-rate", type=int, default=350)
    p.add_argument("--p90-us", type=int, default=9566)
    p.add_argument("--rates", type=int, nargs="+", default=None)
    p.add_argument("--scenarios", nargs="+", default=None)
    p.add_argument("--shuffle", action="store_true", help="Shuffle run order across policies and repeats")
    p.add_argument("--trace-file", type=Path, default=None)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    if args.seconds is None:
        if args.suite == "nvme":
            args.seconds = 2.0
        elif args.suite == "nvme-audit":
            args.seconds = 5.0
        elif args.suite == "capacity-probe":
            args.seconds = 8.0
        elif args.suite == "singler-audit":
            args.seconds = 12.0
        else:
            args.seconds = 15.0
    if args.repeats is None:
        args.repeats = 2 if args.suite == "capacity-probe" else 10
    if args.warmup_reads is None:
        args.warmup_reads = 2048 if args.suite == "nvme-audit" else 128

    cal = json.loads(args.cal_json.read_text()) if args.cal_json and args.cal_json.is_file() else None
    rates, scenarios, configs = suite_plan(args, cal)
    planned = len(rates) * len(scenarios) * len(configs) * args.repeats
    est_min = planned * (args.seconds + 0.6) / 60.0
    print(f"Suite={args.suite}: {planned} runs ({args.seconds}s x {args.repeats}, "
          f"rates={rates}, scenarios={scenarios}, configs={len(configs)}), est ~{est_min:.1f} min",
          flush=True)
    if args.dry_run:
        return

    args.output.mkdir(parents=True, exist_ok=args.resume)
    cal_dir = args.output / "calibration"
    cal_dir.mkdir(exist_ok=True)
    if cal is None and args.suite in ("calibrate", "capacity-probe", "nvme", "nvme-audit", "singler-audit"):
        cal = run_calibration(args, cal_dir)
        if args.suite == "calibrate":
            return
        rates, scenarios, configs = suite_plan(args, cal)

    sr_iter_map = {}
    if args.suite == "singler-audit":
        sr_iter_map = run_iterative_singler(args, cal_dir, rates, scenarios)

    if args.suite == "trace":
        trace_rate = rates[0]
        trace_count = round(trace_rate * args.seconds)
        target_mib = max(1, args.a.stat().st_size // (1024 * 1024))
        tfile = args.trace_file or (args.output / "locality-trace.csv")
        if not tfile.is_file():
            generate_locality_trace(tfile, trace_count, target_mib, trace_rate, write_pct=20, seed=args.seed)
        for cfg in configs:
            cfg["extra_args"] += ["--trace", str(tfile)]

    runs_dir = args.output / "runs"
    runs_dir.mkdir(exist_ok=True)
    schedule = []
    for rate in rates:
        count = round(rate * args.seconds)
        for scenario in scenarios:
            scen_cfgs = configs
            if sr_iter_map:
                s_entry = sr_iter_map.get(f"{scenario}|{rate}", {})
                scen_cfgs = [
                    make_cfg(c["name"], "single-r", s_entry[c["name"]]["d_us"], 0, 0,
                             ["--hedge-prob", f"{s_entry[c['name']]['q']:.4f}"])
                    if c["name"] in s_entry else c
                    for c in configs
                ]
            for repeat in range(args.repeats):
                shift = repeat % len(scen_cfgs)
                for cfg in scen_cfgs[shift:] + scen_cfgs[:shift]:
                    schedule.append((rate, count, scenario, repeat, cfg))
    if args.shuffle or args.suite in ("nvme-audit", "ablation", "singler-audit"):
        random.Random(args.seed + 999).shuffle(schedule)

    rows = []
    traces = {}
    total_runs = len(schedule)
    for order_idx, (rate, count, scenario, repeat, cfg) in enumerate(schedule):
        case = f"r{rate}-{scenario}-rep{repeat}-{cfg['name']}"
        cdir = runs_dir / case
        prefix = cdir / "run"
        env_p = Path(f"{prefix}-environment.json")
        loaded = False
        if args.resume and env_p.is_file():
            try:
                metrics = summarize(prefix)
                require(metrics["logical_reads"] == count, "count mismatch")
                loaded = True
                print(f"[{order_idx + 1}/{total_runs}] {case} [resumed]", flush=True)
            except (OSError, ValueError):
                shutil.rmtree(cdir)
        if not loaded:
            print(f"[{order_idx + 1}/{total_runs}] {case}", flush=True)
            cdir.mkdir(exist_ok=True)
            metrics, _ = measured_case(args, prefix, cfg, count, rate, scenario)
        logical = read_rows(Path(f"{prefix}-logical.csv"))
        t_hash = hashlib.sha256(
            repr([(r["start_ns"], r.get("is_write", 0), r["offset"]) for r in logical]).encode()
        ).hexdigest()
        key_trace = (rate, "--write-pct" in cfg.get("extra_args", []))
        require(traces.setdefault(key_trace, t_hash) == t_hash, f"trace mismatch: {case}")
        rows.append({
            "case": case, "order_idx": order_idx, "suite": args.suite,
            "label": cfg["name"], "mode": cfg["mode"], "rate": rate,
            "scenario": scenario, "repeat": repeat, "delay_us": cfg["delay_us"],
            "permits": cfg["permits"], "threshold": cfg["threshold"],
            "trace_sha256": t_hash, **metrics,
        })
        write_csv(args.output / "summary.csv", rows)

    print_summary_table(rows)


if __name__ == "__main__":
    main()
