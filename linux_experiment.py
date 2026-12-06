#!/usr/bin/env python3
"""Run the three Milestone 3 studies on separate Linux block devices."""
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

from tools import BLOCK, percentile, read_rows, require, run, summarize


def shell(*args):
    return subprocess.check_output(args, text=True).strip()


def storage(path):
    source = shell("findmnt", "-n", "-o", "SOURCE", "--target", str(path))
    parent = shell("lsblk", "-n", "-d", "-o", "PKNAME", source)
    require(bool(parent), f"cannot identify a physical parent for {path}")
    drive = shell("lsblk", "-d", "-n", "-o", "TYPE,ROTA,MODEL,TRAN", f"/dev/{parent}")
    require(drive.split()[0] == "disk", f"expected a physical drive for {path}: {drive}")
    return {"source": source, "parent": parent, "drive": drive,
            "filesystem": shell("findmnt", "-n", "-o", "FSTYPE", "--target", str(path))}


class Noise:
    """One worker per outstanding slot, issuing aligned random direct reads."""

    def __init__(self, path, depth, seed, phase="initial"):
        self.path, self.depth, self.seed, self.phase = path, depth, seed, phase
        self.start_gate = threading.Event()
        self.stop = threading.Event()
        self.ready = threading.Barrier(depth + 1)
        self.records = [{} for _ in range(depth)]
        self.threads = [threading.Thread(target=self.work, args=(index,), daemon=True)
                        for index in range(depth)]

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
                    record["first_issue_ns"] = time.monotonic_ns()
                    done = 0
                    while not self.stop.is_set():
                        require(os.preadv(fd, [buf], rng.randrange(blocks) * BLOCK) == BLOCK,
                                f"short interference read from {self.path}")
                        done += 1
                    record.update(reads=done, end_ns=time.monotonic_ns())
            finally:
                os.close(fd)
        except (OSError, ValueError, threading.BrokenBarrierError) as exc:
            record["error"] = str(exc)
            self.ready.abort()

    def __enter__(self):
        for worker in self.threads:
            worker.start()
        try:
            self.ready.wait(timeout=5)
        except threading.BrokenBarrierError:
            self.stop.set()
            self.start_gate.set()
            for worker in self.threads:
                worker.join()
            raise ValueError(f"could not prepare interference on {self.path}: {self.records}")
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.start_gate.set()
        for worker in self.threads:
            worker.join()

    def check(self):
        require(all(row.get("reads", 0) > 0 and "error" not in row for row in self.records),
                f"interference did not complete on {self.path}: {self.records}")


def write_table(path, rows):
    with path.open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys(), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def measured(args, prefix, mode, count, depth, delay=0, cap=0, threshold=0, rate=0,
             scenario="none"):
    origin = None
    noises = []
    with ExitStack() as cleanup:
        if scenario in ("a", "both", "transition"):
            noises.append(cleanup.enter_context(Noise(args.noise_a, args.noise_depth, args.seed + 1000)))
        if scenario in ("b", "both", "transition"):
            phase = "transition" if scenario == "transition" else "initial"
            noises.append(cleanup.enter_context(Noise(args.noise_b, args.noise_depth,
                                                       args.seed + 2000, phase)))
        for noise in noises:
            if noise.phase == "initial":
                noise.start_gate.set()
        if noises:
            time.sleep(0.2)
        with run(args.binary, args.a, args.b, prefix, mode, count, depth, delay,
                 cap, threshold, args.seed, rate) as process:
            try:
                header = process.stdout.readline()
                require(header.startswith("Origin monotonic ns: "), "read engine failed to start")
                origin = int(header.split(": ")[1])
                if scenario == "transition":
                    target = origin + int(args.seconds * 500_000_000)
                    time.sleep(max(0, (target - time.monotonic_ns()) / 1e9))
                    require(process.poll() is None, "reader finished before transition")
                    noises[-1].start_gate.set()
                output, _ = process.communicate(timeout=max(60, args.seconds * 20))
                require(process.returncode == 0, f"reader exited {process.returncode}: {output}")
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGINT)
                    process.wait(timeout=15)

    for noise in noises:
        noise.check()
    transition = (min(row["first_issue_ns"] for row in noises[-1].records) - origin
                  if scenario == "transition" else None)
    summary = summarize(prefix)
    require(summary["logical_reads"] == count and summary["invalid_replicas"] == 0,
            f"incomplete or invalid foreground reads: {prefix}")
    Path(f"{prefix}-environment.json").write_text(json.dumps({
        "origin_monotonic_ns": origin, "transition_ns": transition,
        "background": [{"file": str(n.path), "workers": n.records} for n in noises],
    }, indent=2) + "\n")
    return summary, transition


def calibrate(args, fixed_rates=None):
    folder = args.output / "calibration"
    folder.mkdir(exist_ok=True)
    rows = []
    for mode in ("disk-a", "disk-b", "less-busy"):
        for repeat in range(args.repeats):
            prefix = folder / f"{mode}-r{repeat}"
            result, _ = measured(args, prefix, mode, 256, 1)
            rows.append({"mode": mode, "repeat": repeat, **result})
    write_table(folder / "summary.csv", rows)

    if fixed_rates is not None:
        rates = list(fixed_rates)
    else:
        capacity = sum(sum(row["useful_reads_per_sec"] for row in rows if row["mode"] == mode)
                       / args.repeats for mode in ("disk-a", "disk-b"))
        rates = [max(1, round(capacity * share)) for share in (0.35, 0.70)]
    require(rates[0] < rates[1], "calibration could not distinguish the two offered rates")
    paced_count = max(256, round(args.seconds * rates[1]) if args.unified else 3 * rates[1])
    prefix = folder / "paced-moderate"
    measured(args, prefix, "less-busy", paced_count, args.depth, rate=rates[1])
    samples = [(row["end_ns"] - row["start_ns"]) / 1000
               for row in read_rows(Path(f"{prefix}-logical.csv"))]
    candidates = [math.ceil(percentile(samples, p)) for p in (.75, .90, .95)]
    trials = []
    for delay in sorted(set(candidates)):
        result, _ = measured(args, folder / f"fixed-{delay}", "fixed", paced_count,
                             args.depth, delay=delay, rate=rates[1])
        trials.append({"delay_us": delay, **result})
    write_table(folder / "hedge-candidates.csv", trials)
    return rates, candidates


def phase_peak_losers(selected, attempts):
    by_id = {}
    for attempt in attempts:
        by_id.setdefault(attempt["id"], 0)
        by_id[attempt["id"]] += 1
    events = []
    for row in selected:
        if row["winner"] >= 0 and by_id.get(row["id"], 0) == 2 and row["drained_ns"] > row["end_ns"]:
            events.extend(((row["end_ns"], 1), (row["drained_ns"], -1)))
    active = peak = 0
    for _, change in sorted(events):
        active += change
        peak = max(peak, active)
    return peak


def phase_rows(prefix, transition, case):
    logical = read_rows(Path(f"{prefix}-logical.csv"))
    replicas = read_rows(Path(f"{prefix}-replica.csv"))
    rows = []
    for phase, before in (("a", True), ("both", False)):
        selected = [row for row in logical if (row["start_ns"] < transition) == before]
        ids = {row["id"] for row in selected}
        attempts = [row for row in replicas if row["id"] in ids]
        require(bool(selected), f"no arrivals in phase {phase} for {case}")
        latencies = [(r["end_ns"] - r["start_ns"]) / 1000 for r in selected]
        rows.append({
            "case": case, "phase_at_arrival": phase, "logical_reads": len(selected),
            "p50_us": percentile(latencies, .50),
            "p99_us": percentile(latencies, .99),
            "replicas_per_success": len(attempts) / len(selected),
            "alternate_wins": sum(r["attempt"] == 2 and r["winner"] for r in attempts),
            "peak_outstanding_losers": phase_peak_losers(selected, attempts),
            "admitted_after_transition": sum(r["admitted_ns"] >= transition for r in selected),
            "finished_after_transition": sum(r["end_ns"] >= transition for r in selected),
        })
    return rows


def parse_pair(text, depth):
    parts = text.split(":")
    require(len(parts) == 2, f"invalid P:T pair: {text}")
    cap, thresh = int(parts[0]), int(parts[1])
    require(1 <= cap <= 4096 and 0 <= thresh < depth,
            f"out-of-range P:T pair {text} for depth {depth}")
    return cap, thresh


def build_schedule(args, delay, candidates):
    if args.fixed_delays is not None:
        fixed_delays = sorted(set(args.fixed_delays))
    elif args.unified:
        fixed_delays = sorted(set([*candidates, 12500, 16000, 22000]))
    else:
        fixed_delays = [delay]

    if args.thresholds is not None:
        thresholds = list(dict.fromkeys(args.thresholds))
    elif args.unified:
        thresholds = [t for t in (1, 2, 4, 0) if t < args.depth]
    else:
        thresholds = [args.threshold]

    if args.budget_delays is not None:
        budget_delays = [d for d in sorted(set(args.budget_delays)) if d != delay]
    elif args.unified:
        cand_low = candidates[0] if len(candidates) >= 3 else round(delay * 0.78)
        cand_high = candidates[2] if len(candidates) >= 3 else round(delay * 1.07)
        budget_delays = [d for d in sorted(set([cand_low, cand_high, 12500])) if d != delay]
    else:
        budget_delays = []

    if args.budget_delta_configs is not None:
        delta_pairs = [parse_pair(item, args.depth) for item in args.budget_delta_configs]
    elif args.unified:
        delta_pairs = [(cap, thresh) for cap, thresh in ((2, args.threshold), (4, 4))
                       if thresh < args.depth]
    else:
        delta_pairs = []

    if args.unified:
        fixed_delays = sorted(set(fixed_delays) | set(budget_delays))

    if args.early_thresholds is not None:
        early_thresholds = list(dict.fromkeys(args.early_thresholds))
    elif args.unified:
        early_thresholds = [t for t in (1, 0) if t < args.depth]
    else:
        early_thresholds = []

    early_permits = args.early_permits if args.early_permits is not None else args.permits

    base = [("round-robin", 0, 0, 0), ("less-busy", 0, 0, 0)]
    base += [("fixed", d, 0, 0) for d in fixed_delays]
    base += [("budget", delay, cap, thresh) for thresh in thresholds for cap in args.permits]
    base += [("budget", d, cap, thresh) for d in budget_delays for cap, thresh in delta_pairs]
    base += [("budget-early", delay, cap, thresh)
             for thresh in early_thresholds for cap in early_permits]
    base = list(dict.fromkeys(base))
    return {
        "fixed_delays_us": fixed_delays,
        "thresholds": thresholds,
        "budget_delays_us": budget_delays,
        "budget_delta_configs": delta_pairs,
        "early_thresholds": early_thresholds,
        "early_permits": early_permits,
        "base_configs": base,
    }


def validate_case(prefix, rate, count, mode, cap, scenario, traces):
    env_file = Path(f"{prefix}-environment.json")
    logical_file = Path(f"{prefix}-logical.csv")
    replica_file = Path(f"{prefix}-replica.csv")
    require(env_file.is_file() and logical_file.is_file() and replica_file.is_file(),
            f"missing output files for {prefix}")
    env = json.loads(env_file.read_text())
    transition = env.get("transition_ns")
    if scenario == "transition":
        require(transition is not None, f"missing transition timestamp for {prefix}")
    metrics = summarize(prefix)
    require(metrics["logical_reads"] == count and metrics["invalid_replicas"] == 0,
            f"incomplete or invalid foreground reads: {prefix}")
    logical = read_rows(logical_file)
    trace = [(r["start_ns"], r["offset"]) for r in logical]
    require(all(start == i * 1_000_000_000 // rate for i, (start, _) in enumerate(trace)),
            f"arrival mismatch: {prefix}")
    trace_hash = hashlib.sha256(repr(trace).encode()).hexdigest()
    require(traces.setdefault(rate, trace_hash) == trace_hash, f"trace mismatch: {prefix}")
    if mode in ("budget", "budget-early"):
        require(metrics["peak_active_permits"] <= cap, f"permit overrun: {prefix}")
    return metrics, transition, trace_hash


def experiment(args):
    drives = [storage(path) for path in (args.a, args.b)]
    require(drives[0]["parent"] != drives[1]["parent"], "replicas share a physical parent")
    files = (args.a, args.b, args.noise_a, args.noise_b)
    require(len({(p.stat().st_dev, p.stat().st_ino) for p in files}) == 4,
            "replica and interference files must be distinct")
    require(all(replica.stat().st_dev == noise.stat().st_dev
                for replica, noise in zip(files[:2], files[2:])),
            "each noise file must be on its replica filesystem")
    require(all(p.stat().st_size >= BLOCK and p.stat().st_size % BLOCK == 0 for p in files),
            "use aligned benchmark files")
    digests = []
    for path in files[:2]:
        with path.open("rb") as stream:
            digests.append(hashlib.file_digest(stream, "sha256").hexdigest())
    require(digests[0] == digests[1], "replica SHA-256 hashes differ")

    env_path = args.output / "environment.json"
    if args.resume and env_path.is_file():
        settings = json.loads(env_path.read_text())
        for field, actual in (("seconds", args.seconds), ("repeats", args.repeats),
                              ("seed", args.seed), ("logical_depth", args.depth),
                              ("noise_depth_per_drive", args.noise_depth)):
            require(settings.get(field) == actual,
                    f"resume mismatch on {field}: expected {settings.get(field)}, got {actual}")
        rates = settings["rates"]
        candidates = settings["candidate_delays_us"]
        delay = settings["selected_delay_us"]
        if "schedule" in settings:
            schedule = settings["schedule"]
        else:
            schedule = build_schedule(args, delay, candidates)
    else:
        args.output.mkdir(parents=True, exist_ok=args.resume)
        if args.rates is not None and args.base_delay_us is not None:
            rates = list(args.rates)
            delay = args.base_delay_us
            candidates = sorted(set(args.fixed_delays)) if args.fixed_delays else [delay]
        else:
            rates, candidates = calibrate(args, fixed_rates=args.rates)
            delay = args.base_delay_us if args.base_delay_us is not None else candidates[1]
        schedule = build_schedule(args, delay, candidates)
        settings = {
            "kernel": shell("uname", "-srmo"), "drives": drives, "replica_sha256": digests[0],
            "files": {str(p): p.stat().st_size for p in files}, "rates": rates,
            "candidate_delays_us": candidates, "selected_delay_us": delay,
            "delay_rule": "locked --base-delay-us" if args.base_delay_us is not None
                          else "p90 of the independent moderate-load less-busy calibration",
            "unified": args.unified, "seconds": args.seconds, "repeats": args.repeats,
            "seed": args.seed, "logical_depth": args.depth, "physical_depth": 4 * args.depth,
            "noise_depth_per_drive": args.noise_depth, "permit_counts": args.permits,
            "threshold": args.threshold, "schedule": schedule,
            "cpu_affinity": sorted(os.sched_getaffinity(0)),
            "cache_protocol": "4 KiB O_DIRECT for all reads, identical traces and noise warmup; device caches left enabled",
        }
        env_path.write_text(json.dumps(settings, indent=2) + "\n")

    regular = [tuple(item) for item in schedule["base_configs"]]
    conditions = [(rate, scenario) for rate in rates for scenario in ("none", "a", "b", "both")]
    conditions.append((rates[1], "transition"))

    planned_runs = 0
    for _, scenario in conditions:
        configs = regular.copy()
        if scenario == "transition":
            configs += [("budget", delay, cap, 0) for cap in args.permits]
        planned_runs += len(list(dict.fromkeys(configs))) * args.repeats
    est_hours = planned_runs * (args.seconds + 0.6) / 3600
    print(f"Locked rates={rates}, delay_us={delay}, fixed_delays={schedule['fixed_delays_us']}, "
          f"planned_runs={planned_runs} (~{est_hours:.2f} h)", flush=True)
    if args.calibrate_only:
        return

    runs = args.output / "runs"
    runs.mkdir(exist_ok=True)
    traces = {}
    summary_rows = []
    transition_rows = []
    reused = 0
    executed = 0

    with (args.output / "summary.csv").open("w", newline="") as stream:
        writer = None
        for rate, scenario in conditions:
            configs = regular.copy()
            if scenario == "transition":
                configs += [("budget", delay, cap, 0) for cap in args.permits]
            configs = list(dict.fromkeys(configs))
            count = round(rate * args.seconds)
            for repeat in range(args.repeats):
                shift = repeat % len(configs)
                for mode, hedge_delay, cap, threshold in configs[shift:] + configs[:shift]:
                    case = f"rate{rate}-{scenario}-r{repeat}-{mode}-{hedge_delay}-{cap}-{threshold}"
                    folder = runs / case
                    prefix = folder / "run"
                    loaded = False
                    if args.resume and folder.is_dir():
                        try:
                            metrics, transition, trace_hash = validate_case(
                                prefix, rate, count, mode, cap, scenario, traces)
                            loaded = True
                            reused += 1
                            print(f"{case} [resumed]", flush=True)
                        except (OSError, ValueError, KeyError, json.JSONDecodeError):
                            shutil.rmtree(folder)
                    if not loaded:
                        print(case, flush=True)
                        folder.mkdir(exist_ok=True)
                        metrics, transition = measured(
                            args, prefix, mode, count, args.depth,
                            hedge_delay, cap, threshold, rate, scenario)
                        metrics, transition, trace_hash = validate_case(
                            prefix, rate, count, mode, cap, scenario, traces)
                        executed += 1
                    if transition is not None:
                        transition_rows.extend(phase_rows(prefix, transition, case))
                    row = {"case": case, "environment": "native-linux", "mode": mode,
                           "depth": args.depth, "interference": scenario, "repeat": repeat,
                           "seed": args.seed, "delay_us": hedge_delay, "permit_limit": cap,
                           "threshold": threshold, "offered_reads_per_sec": rate,
                           "trace_sha256": trace_hash, "transition_ns": transition, **metrics}
                    summary_rows.append(row)
                    if writer is None:
                        writer = csv.DictWriter(stream, fieldnames=row.keys(), lineterminator="\n")
                        writer.writeheader()
                    writer.writerow(row)
                    stream.flush()
    write_table(args.output / "transition-phases.csv", transition_rows)
    print(f"Completed: total={len(summary_rows)}, executed={executed}, reused={reused}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for path in ("a", "b", "noise_a", "noise_b", "output"):
        parser.add_argument(path, type=Path)
    parser.add_argument("--binary", type=Path, default=Path("./mirror"))
    parser.add_argument("--seconds", type=float, default=None)
    parser.add_argument("--depth", type=int, default=8)
    parser.add_argument("--noise-depth", type=int, default=2)
    parser.add_argument("--repeats", type=int, default=None)
    parser.add_argument("--permits", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--threshold", type=int, default=1)
    parser.add_argument("--seed", type=int, default=720)
    parser.add_argument("--unified", action="store_true",
                        help="Run the unified 10s x 5 matrix across Delta, P x T, and budget-early")
    parser.add_argument("--calibrate-only", action="store_true",
                        help="Calibrate rates/delays, write environment.json, and exit")
    parser.add_argument("--resume", action="store_true",
                        help="Resume into an existing output directory, reusing validated runs")
    parser.add_argument("--rates", type=int, nargs=2, metavar=("LOW", "HIGH"), default=None)
    parser.add_argument("--base-delay-us", type=int, default=None)
    parser.add_argument("--fixed-delays", type=int, nargs="+", default=None)
    parser.add_argument("--budget-delays", type=int, nargs="+", default=None)
    parser.add_argument("--budget-delta-configs", nargs="+", default=None,
                        help="Pairs like 2:1 4:4 for budget Delta sweep")
    parser.add_argument("--thresholds", type=int, nargs="+", default=None)
    parser.add_argument("--early-thresholds", type=int, nargs="+", default=None)
    parser.add_argument("--early-permits", type=int, nargs="+", default=None)
    args = parser.parse_args()
    if args.seconds is None:
        args.seconds = 10.0 if args.unified else 3.0
    if args.repeats is None:
        args.repeats = 5 if args.unified else 3
    if args.rates is not None and (args.rates[0] < 1 or args.rates[0] >= args.rates[1]):
        parser.error("--rates LOW HIGH requires 1 <= LOW < HIGH")
    if args.base_delay_us is not None and not 0 <= args.base_delay_us <= 10_000_000:
        parser.error("--base-delay-us must be in [0, 10000000]")
    if (args.seconds < 1 or not 1 <= args.depth <= 1024 or args.noise_depth < 1
            or args.repeats < 3 or len(set(args.permits)) not in (2, 3)
            or len(set(args.permits)) != len(args.permits) or not all(1 <= cap <= 4096 for cap in args.permits)
            or not 1 <= args.threshold < args.depth):
        parser.error("use at least 1 second, three repeats, two or three distinct positive permit counts, and a threshold below depth")
    if args.thresholds is not None and not all(0 <= t < args.depth for t in args.thresholds):
        parser.error("all --thresholds values must be in [0, depth)")
    if args.early_thresholds is not None and not all(0 <= t < args.depth for t in args.early_thresholds):
        parser.error("all --early-thresholds values must be in [0, depth)")
    try:
        experiment(args)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
