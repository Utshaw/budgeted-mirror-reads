#!/usr/bin/env python3
"""Conference study orchestrator (Phases 1-3):
Supports steady-state (with SingleR, rate-cap, adaptive, drain, early, cancel),
overload sweeps, Poisson/burst arrivals, correlated stall-burst recovery,
mixed 70/30 R/W, trace replay, and full resumability."""
import argparse
from contextlib import ExitStack
import csv
import hashlib
import json
import math
import mmap
import os
from pathlib import Path
import random
import shutil
import signal
import subprocess
import threading
import time

from solve_singler import load_samples_us, solve_singler
from tools import BLOCK, read_rows, require, run, summarize


def shell(*args):
    return subprocess.check_output(args, text=True).strip()


def storage(path):
    source = shell("findmnt", "-n", "-o", "SOURCE", "--target", str(path))
    parent = shell("lsblk", "-n", "-d", "-o", "PKNAME", source)
    if not parent:
        parent = Path(source).name
    drive = shell("lsblk", "-d", "-n", "-o", "TYPE,ROTA,MODEL,TRAN", f"/dev/{parent}")
    return {"source": source, "parent": parent, "drive": drive,
            "filesystem": shell("findmnt", "-n", "-o", "FSTYPE", "--target", str(path))}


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
        except (OSError, ValueError, threading.BrokenBarrierError) as exc:
            record["error"] = str(exc)
            self.ready.abort()

    def activate(self, origin_ns):
        if self.delay_start_s > 0.0:
            target = origin_ns + int(self.delay_start_s * 1e9)
            time.sleep(max(0.0, (target - time.monotonic_ns()) / 1e9))
        self.start_gate.set()
        if self.stop_after_s is not None:
            remaining = max(0.0, self.stop_after_s)
            self._stop_timer = threading.Timer(remaining, self.stop.set)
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

    noises = []
    origin = None
    with ExitStack() as stack:
        noise_depth = cfg.get("noise_depth", args.noise_depth)
        if scenario in ("a", "both"):
            noises.append(stack.enter_context(TimedNoise(args.noise_a, noise_depth, args.seed + 1000)))
        if scenario == "both":
            noises.append(stack.enter_context(TimedNoise(args.noise_b, noise_depth, args.seed + 2000)))
        elif scenario == "transition":
            noises.append(stack.enter_context(TimedNoise(args.noise_a, noise_depth, args.seed + 1000)))
            noises.append(stack.enter_context(TimedNoise(
                args.noise_b, noise_depth, args.seed + 2000,
                delay_start_s=args.seconds * 0.5)))
        elif scenario == "stall-burst":
            # Quiet [0..0.3T], heavy burst [0.3T..0.6T], recovery [0.6T..1.0T]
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
                output, _ = proc.communicate(timeout=max(120, int(args.seconds * 15)))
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
    if "output" in locals():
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


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for path in ("a", "b", "noise_a", "noise_b", "output"):
        p.add_argument(path, type=Path)
    p.add_argument("--binary", type=Path, default=Path("./mirror"))
    p.add_argument("--suite", choices=("steady", "overload", "burst", "stall-recovery", "rw70", "cancel"),
                   required=True)
    p.add_argument("--seconds", type=float, default=30.0)
    p.add_argument("--repeats", type=int, default=10)
    p.add_argument("--depth", type=int, default=16)
    p.add_argument("--noise-depth", type=int, default=2)
    p.add_argument("--seed", type=int, default=720)
    p.add_argument("--base-rate", type=int, default=240, help="Moderate rate (reads/s) reference")
    p.add_argument("--p90-us", type=int, default=9566, help="Idle/moderate p90 calibration in us")
    p.add_argument("--rates", type=int, nargs="+", default=None, help="Explicit offered rates")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()

    p90 = args.p90_us
    high_delta = round(p90 * 1.67)  # ~16 ms
    max_delta = round(p90 * 2.30)   # ~22 ms

    # Calibration samples (optional) to derive SingleR baselines when steady calibration CSV exists
    singler_cfgs = [
        make_cfg("singler-b15", "single-r", max(1000, round(p90 * 1.3)), 0, 0, ["--hedge-prob", "0.50"]),
        make_cfg("singler-b30", "single-r", p90, 0, 0, ["--hedge-prob", "0.60"]),
    ]
    cal_dir = args.output / "singler-cal"

    if args.suite == "steady":
        rates = args.rates or [round(args.base_rate * 0.5), args.base_rate]
        scenarios = ["none", "a", "both"]
        configs = [
            make_cfg("rr", "round-robin"),
            make_cfg("lb", "less-busy"),
            make_cfg("fix-p90", "fixed", p90),
            make_cfg("fix-16ms", "fixed", high_delta),
            make_cfg("fix-22ms", "fixed", max_delta),
            make_cfg("bud-2-1-p90", "budget", p90, 2, 1),
            make_cfg("bud-4-4-125", "budget", round(p90 * 1.3), 4, 4),
            make_cfg("early-2-0-p90", "budget-early", p90, 2, 0),
            make_cfg("ratecap-15", "rate-cap", p90, 0, 0, ["--extra-load", "0.15", "--rate-cap-burst", "10"]),
            make_cfg("ratecap-35", "rate-cap", p90, 0, 0, ["--extra-load", "0.35", "--rate-cap-burst", "10"]),
            make_cfg("adapt-p90", "adaptive", p90, 0, 0, ["--adapt-quantile", "0.90", "--adapt-mult", "1.3"]),
            make_cfg("adapt-bud-4-4", "adaptive-budget", p90, 4, 4, ["--adapt-quantile", "0.90", "--adapt-mult", "1.3"]),
        ]
    elif args.suite == "overload":
        # Sweep offered load toward 105% capacity (rates supplied by caller after capacity probe)
        rates = args.rates or [140, 220, 280, 340, 400]
        scenarios = ["none", "a"]
        configs = [
            make_cfg("lb", "less-busy"),
            make_cfg("fix-p90", "fixed", p90),
            make_cfg("fix-16ms", "fixed", high_delta),
            make_cfg("fix-cancel", "fixed-cancel", p90),
            make_cfg("bud-2-1", "budget", p90, 2, 1),
            make_cfg("bud-4-4", "budget", round(p90 * 1.3), 4, 4),
            make_cfg("early-4-0", "budget-early", p90, 4, 0),
            make_cfg("ratecap-20", "rate-cap", p90, 0, 0, ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
            make_cfg("adapt-bud", "adaptive-budget", p90, 4, 4, ["--adapt-quantile", "0.90", "--adapt-mult", "1.3"]),
        ]
    elif args.suite == "burst":
        rates = args.rates or [round(args.base_rate * 0.75)]
        scenarios = ["none", "a"]
        burst_args = ["--arrival", "burst", "--burst-rate", str(round(args.base_rate * 2.0)),
                      "--burst-ms", "1000", "--burst-period-ms", "4000"]
        configs = [
            make_cfg("lb-burst", "less-busy", extra_args=burst_args),
            make_cfg("fix-p90-burst", "fixed", p90, extra_args=burst_args),
            make_cfg("fix-16ms-burst", "fixed", high_delta, extra_args=burst_args),
            make_cfg("bud-4-4-burst", "budget", round(p90 * 1.3), 4, 4, extra_args=burst_args),
            make_cfg("early-4-0-burst", "budget-early", p90, 4, 0, extra_args=burst_args),
            make_cfg("ratecap-20-burst", "rate-cap", p90, 0, 0,
                     extra_args=burst_args + ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
        ]
    elif args.suite == "stall-recovery":
        rates = args.rates or [round(args.base_rate * 0.85)]
        scenarios = ["stall-burst"]
        configs = [
            make_cfg("lb", "less-busy"),
            make_cfg("fix-p90", "fixed", p90),
            make_cfg("fix-16ms", "fixed", high_delta),
            make_cfg("bud-4-4", "budget", round(p90 * 1.3), 4, 4),
            make_cfg("bud-2-0", "budget", p90, 2, 0),
            make_cfg("early-2-0", "budget-early", p90, 2, 0),
            make_cfg("ratecap-20", "rate-cap", p90, 0, 0, ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
        ]
    elif args.suite == "rw70":
        rates = args.rates or [round(args.base_rate * 0.5), args.base_rate]
        scenarios = ["none", "a"]
        rw_args = ["--write-pct", "30"]
        configs = [
            make_cfg("lb-rw", "less-busy", extra_args=rw_args),
            make_cfg("fix-p90-rw", "fixed", p90, extra_args=rw_args),
            make_cfg("fix-16ms-rw", "fixed", high_delta, extra_args=rw_args),
            make_cfg("bud-4-4-rw", "budget", round(p90 * 1.3), 4, 4, extra_args=rw_args),
            make_cfg("ratecap-20-rw", "rate-cap", p90, 0, 0,
                     extra_args=rw_args + ["--extra-load", "0.20", "--rate-cap-burst", "10"]),
        ]
    else:  # cancel ablation
        rates = args.rates or [round(args.base_rate * 0.5), args.base_rate]
        scenarios = ["a", "both"]
        configs = [
            make_cfg("fix-nocancel", "fixed", p90),
            make_cfg("fix-cancel", "fixed-cancel", p90),
            make_cfg("bud-nocancel", "budget", p90, 4, 4),
            make_cfg("bud-cancel", "budget-cancel", p90, 4, 4),
        ]

    planned = len(rates) * len(scenarios) * len(configs) * args.repeats
    est_min = planned * (args.seconds + 0.6) / 60.0
    print(f"Suite={args.suite}: {planned} runs ({args.seconds}s x {args.repeats}, "
          f"rates={rates}, scenarios={scenarios}, configs={len(configs)}), est ~{est_min:.1f} min",
          flush=True)
    if args.dry_run:
        return

    args.output.mkdir(parents=True, exist_ok=args.resume)
    runs_dir = args.output / "runs"
    runs_dir.mkdir(exist_ok=True)
    if args.suite == "steady":
        # Derive empirical SingleR operating points from an independent less-busy run
        cal_dir.mkdir(exist_ok=True)
        cal_prefix = cal_dir / "cal-lb"
        if not Path(f"{cal_prefix}-logical.csv").is_file():
            measured_case(args, cal_prefix, make_cfg("cal-lb", "less-busy"),
                          round(args.base_rate * 15), args.base_rate, "none")
        samples = load_samples_us([Path(f"{cal_prefix}-logical.csv")])
        for beta, label in ((0.15, "singler-15"), (0.35, "singler-35")):
            d_opt, q_opt, _, _ = solve_singler(samples, beta, 0.99)
            print(f"Solved SingleR {label} (beta={beta}): d*={d_opt}us, q*={q_opt:.4f}", flush=True)
            configs.append(make_cfg(label, "single-r", d_opt, 0, 0, ["--hedge-prob", f"{q_opt:.4f}"]))

    rows = []
    traces = {}
    for rate in rates:
        count = round(rate * args.seconds)
        for scenario in scenarios:
            for repeat in range(args.repeats):
                shift = repeat % len(configs)
                for cfg in configs[shift:] + configs[:shift]:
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
                            print(f"{case} [resumed]", flush=True)
                        except (OSError, ValueError):
                            shutil.rmtree(cdir)
                    if not loaded:
                        print(case, flush=True)
                        cdir.mkdir(exist_ok=True)
                        metrics, _ = measured_case(args, prefix, cfg, count, rate, scenario)
                    logical = read_rows(Path(f"{prefix}-logical.csv"))
                    t_hash = hashlib.sha256(
                        repr([(r["start_ns"], r.get("is_write", 0), r["offset"]) for r in logical]).encode()
                    ).hexdigest()
                    key_trace = (rate, cfg.get("mode", "").endswith("rw") or "--write-pct" in cfg.get("extra_args", []))
                    require(traces.setdefault(key_trace, t_hash) == t_hash, f"trace mismatch: {case}")
                    rows.append({
                        "case": case, "suite": args.suite, "label": cfg["name"],
                        "mode": cfg["mode"], "rate": rate, "scenario": scenario,
                        "repeat": repeat, "delay_us": cfg["delay_us"],
                        "permits": cfg["permits"], "threshold": cfg["threshold"],
                        "trace_sha256": t_hash, **metrics,
                    })
                    write_csv(args.output / "summary.csv", rows)


if __name__ == "__main__":
    main()
